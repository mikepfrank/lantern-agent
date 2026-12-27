"""Cold build, incremental append and selector parity for segmented rooms."""

from contextlib import closing
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from uuid import uuid4

from lantern.compaction_annotations import CompactionNotice
from lantern.rolling_history import RawTurn, iter_rollout_turns, sealed_ranges, without_environment
from lantern.rolling_request import prepare_rolling_request
from lantern.turn_index import _path, assert_new_call, indexed_prior, warm_index
from lantern.turn_threads import SCHEMA, history_segments


def line(kind, **payload):
    return (json.dumps(dict(type=kind, payload=payload)) + "\n").encode()


def event(kind, turn, **fields):
    return line("event_msg", type=kind, turn_id=turn, **fields)


def user(text):
    return {"type": "message", "role": "user", "content": text}


def environment(source="harness"):
    return dict(user([{"type": "input_text", "text": "<environment_context>Host</environment_context>"}]),
                internal_chat_message_metadata_passthrough={
                    "content_item_kinds": ["environments.environment_context"],
                    "content_item_metadata": [{"provenance": {"type": source}}]})


def closed(turn, text="Old question", call=None, *, setup=False, end="task_complete"):
    result = event("task_started", turn)
    if setup:
        result += line("response_item", **environment())
    result += line("response_item", **user(text))
    if call:
        result += line("response_item", type="function_call", name="lookup", call_id=call, arguments="{}")
        result += line("response_item", type="function_call_output", call_id=call, output="Original result")
    return result + (event(end, turn) if end else b"")


class TurnIndexTests(unittest.TestCase):
    def setUp(self):
        folder = Path(self.enterContext(TemporaryDirectory()))
        self.home = folder / "codex"
        (self.home / "sessions").mkdir(parents=True)
        self.registry = self.enterContext(closing(sqlite3.connect(self.home / "state_5.sqlite")))
        self.registry.execute("CREATE TABLE threads (id TEXT PRIMARY KEY, rollout_path TEXT)")
        self.chat = self.enterContext(closing(sqlite3.connect(folder / "chat.sqlite")))
        self.chat.executescript(SCHEMA + "CREATE TABLE room(id INTEGER PRIMARY KEY,thread_id TEXT);")
        self.room = str(uuid4())
        self.chat.execute("INSERT INTO room VALUES(1,?)", (self.room,))
        self.chat.commit()
        self.legacy = self.register(self.room, closed("old", call="old-call"))
        self.current = RawTurn("active", (user("Continue."),))

    def register(self, native, data):
        path = self.home / "sessions" / f"rollout-{native}.jsonl"
        path.write_bytes(line("session_meta", id=native) + data)
        self.registry.execute("INSERT INTO threads VALUES(?,?)", (native, str(path)))
        self.registry.commit()
        return path

    def append(self, batch, make, key=None):
        native, key = str(uuid4()), key or str(uuid4())
        path = self.register(native, make(key))
        self.chat.execute("INSERT INTO room_native_turns VALUES(?,?,?,?,0)", (batch, self.room, native, key))
        self.chat.commit()
        return key, path

    def prior(self, **kwargs):
        options = dict(before_batch=10, notices=(), window_tokens=1000, previous_oldest=None,
                       previous_newest=None, image_tokens=2048, bytes_per_token=3, current=self.current)
        return indexed_prior(self.home, self.room, **{**options, **kwargs})

    def test_only_earlier_registered_turns_enter_context(self):
        self.register(str(uuid4()), closed("unrelated"))
        key, path = self.append(8, lambda k: closed(k, "Private question", "new-call", setup=True,
                                                     end="turn_aborted"))
        self.append(10, lambda k: closed(k, end=None))
        self.assertEqual(warm_index(self.home, self.room, before_batch=8), 1)
        prior = self.prior()
        self.assertEqual([v.key for v in prior], ["old", key])
        self.assertEqual(prior[1].items[0], user("Private question"))
        self.assertEqual(prior[1].items[-1]["output"], "Original result")
        self.assertIn(b"environment_context", path.read_bytes())
        self.assertNotIn(b"Private question", _path(self.home).read_bytes())
        self.assertEqual(self.prior(), prior)
        self.assertEqual(self.prior(bytes_per_token=4), prior)
        assert_new_call(self.home, self.room, "fresh-call")
        for previous in ("old-call", "new-call"):
            with self.assertRaisesRegex(ValueError, "previously used"):
                assert_new_call(self.home, self.room, previous)

    def test_warm_cache_reads_suffix_and_preserves_maximum_fit_and_batched_results(self):
        self.legacy.write_bytes(line("session_meta", id=self.room) + b"".join(
            closed(f"turn-{i}", "x" * 300, f"call-{i}") for i in range(80)))
        baseline = tuple(iter_rollout_turns(self.legacy, self.room))
        self.assertEqual(warm_index(self.home, self.room, before_batch=10), 80)
        previous = dict(previous_oldest="turn-63/1", previous_newest="turn-79/3")
        with patch("lantern.turn_index.sealed_ranges", wraps=sealed_ranges) as reader:
            tail = self.prior(**previous)
            self.assertEqual(reader.call_count, 1)
            self.assertGreater(reader.call_args.kwargs["start_at"], self.legacy.stat().st_size // 2)
        self.assertEqual(tail, baseline[63:])
        prepared = {"tools": [{"name": "lookup"}], "instructions": "Test.", "max_output_tokens": 128}
        for mode in ("max_fit", "batched"):
            def select(items):
                return prepare_rolling_request(prepared, list(self.current.items), items, self.current,
                    mode=mode, window_tokens=1000, room_turn=101, batch_size=4, **previous)

            with patch("lantern.transport.central_time", return_value="fixed"):
                self.assertEqual(select(tail), select(baseline))
        self.assertEqual(self.prior(last_scroll={"from_ref": "turn-55/1"}, **previous), baseline[55:])

    def test_historical_and_standalone_compaction_notices_survive_tail_reads(self):
        data = (line("session_meta", id=self.room) + closed("first", "x" * 4000)
                + event("task_started", "old") + line("response_item", **user("Preparation"))
                + line("compacted", window_id="old-window") + event("task_complete", "old")
                + event("task_started", "standalone")
                + event("item_completed", "standalone", item={"type": "ContextCompaction", "id": "live"})
                + event("task_complete", "standalone"))
        self.legacy.write_bytes(data)
        notices = (CompactionNotice("", "annotation:12", "Historical", "Original", checkpoint_key="window:old-window"),
                   CompactionNotice("", "room:99", "Service", "Later", item_id="live"))
        self.prior(window_tokens=1)
        turn, = self.prior(window_tokens=1, notices=notices)
        self.assertEqual(turn.notices_after, {1: ("[Historical, annotation:12] Original", "[Service, room:99] Later")})

    def test_bounded_segment_registry_and_full_warm_validation(self):
        prior = [self.append(i, closed) for i in range(1, 8)]
        warm_index(self.home, self.room, before_batch=8)
        new_key, _ = self.append(8, closed)
        with patch("lantern.turn_threads.history_segments", wraps=history_segments) as registry:
            newest, = self.prior(window_tokens=1)
            self.assertEqual(newest.key, new_key)
            self.assertTrue(all(call.kwargs["after_batch"] >= 6 for call in registry.call_args_list))
        earlier_key, earlier_path = prior[0]
        earlier_path.write_bytes(earlier_path.read_bytes()[:-2])
        with self.assertRaisesRegex(ValueError, "changed"):
            self.prior(window_tokens=1, previous_oldest=earlier_key + "/1", previous_newest=new_key + "/1")
        with self.assertRaisesRegex(ValueError, "changed"):
            warm_index(self.home, self.room, before_batch=10)

    def test_changed_binding_inside_window_rejected_even_if_latest_registration_matches(self):
        self.append(3, closed)
        self.append(4, closed)
        self.prior()
        self.chat.execute("UPDATE room_native_turns SET native_thread=? WHERE batch_id=3", (str(uuid4()),))
        self.chat.commit()
        with self.assertRaisesRegex(ValueError, "differs"):
            self.prior()
        with self.assertRaisesRegex(ValueError, "segments"):
            warm_index(self.home, self.room, before_batch=10)

    def test_stale_source_and_registration_are_rejected(self):
        _, path = self.append(2, closed)
        self.prior()
        path.write_bytes(path.read_bytes()[:-5])
        with self.assertRaisesRegex(ValueError, "changed"):
            self.prior()
        self.chat.execute("DELETE FROM room_native_turns")
        self.chat.commit()
        with self.assertRaisesRegex(ValueError, "segments"):
            self.prior()

    def test_duplicate_ids_in_prior_or_active_turn_reject_without_publishing_partial_cache(self):
        self.prior()
        with self.assertRaisesRegex(ValueError, "repeats"):
            self.prior(current=RawTurn("old", self.current.items))
        historical_call = {"type": "function_call", "name": "lookup", "call_id": "old-call"}
        with self.assertRaisesRegex(ValueError, "previously used"):
            self.prior(current=RawTurn("active", self.current.items + (historical_call,)))
        key, path = self.append(2, lambda k: closed(k, call="old-call"))
        with self.assertRaisesRegex(ValueError, "Duplicate"):
            self.prior()
        with closing(sqlite3.connect(_path(self.home))) as db:
            self.assertEqual(db.execute("SELECT native FROM turns").fetchall(), [("old",)])
        path.write_bytes(path.read_bytes().replace(b"old-call", b"new-call"))
        self.assertEqual(self.prior()[-1].key, key)

    def test_partial_open_or_misbound_prior_file_never_skips_a_turn(self):
        for make, message in ((lambda k: closed(k, end=None), "open turn"),
                              (lambda k: closed(k)[:-2], "incomplete"),
                              (lambda k: closed("another"), "registered room turn"),
                              (lambda k: closed(k) + closed("extra"), "registered room turn")):
            with self.subTest(message=message):
                self.append(3, make)
                with self.assertRaisesRegex(ValueError, message):
                    self.prior()
                self.chat.execute("DELETE FROM room_native_turns")
                self.chat.commit()

    def test_setup_removal_requires_native_provenance_and_remaps_tool_limits(self):
        genuine = user("<environment_context>Host</environment_context>")
        original = RawTurn("a", (genuine,))
        self.assertIs(without_environment(original), original)
        with self.assertRaisesRegex(ValueError, "provenance"):
            without_environment(RawTurn("b", (environment("user"), genuine)))
        tool = {"type": "function_call_output", "call_id": "q", "output": "test"}
        turn = RawTurn("c", (environment(), genuine, tool), {0: ("A",), 1: ("B",)}, {3: 0})
        self.assertEqual(without_environment(turn), RawTurn("c", (genuine, tool), {0: ("A", "B")}, {2: 0}))
