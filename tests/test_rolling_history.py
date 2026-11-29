import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from lantern.rolling_history import iter_rollout_turns, read_dispatch_history


def line(kind, payload):
    return (json.dumps({"type": kind, "payload": payload}) + "\n").encode()


def event(kind, turn, **fields):
    return line("event_msg", {"type": kind, "turn_id": turn, **fields})


def item(kind, **fields):
    return line("response_item", {"type": kind, **fields})


class RawHistoryTests(unittest.TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(TemporaryDirectory())) / "copy.jsonl"
        self.header = line("session_meta", {"id": "fixture"})
        self.first = (event("task_started", "t1") + line("turn_context", {"turn_id": "t1"})
                      + item("message", role="user", content="Original")
                      + item("function_call", name="lookup", call_id="c1", arguments="{}"))
        self.result = item("function_call_output", call_id="c1", output='{"measure": 2}')

    def read(self, contents, thread="fixture"):
        self.path.write_bytes(self.header + contents)
        return list(iter_rollout_turns(self.path, thread))

    def test_original_items_only_across_compaction_and_restart(self):
        checkpoint = line("compacted", {"replacement_history": [
            {"role": "user", "content": "Invented summary"}, {"type": "function_call_output", "call_id": "c1"}]})
        data = (self.first + checkpoint + self.result
                + event("item_completed", "t1", item={"text": "duplicate narrative"})
                + item("message", role="developer", content="previous harness")
                + event("task_complete", "t1") + event("task_started", "t2")
                + item("message", role="user", content="Follow-up") + event("task_complete", "t2"))
        turns = self.read(data)
        self.assertEqual(turns, list(iter_rollout_turns(self.path, "fixture")))
        self.assertEqual([t.key for t in turns], ["t1", "t2"])
        self.assertEqual(turns[0].items, (
            {"type": "message", "role": "user", "content": "Original"},
            {"type": "function_call", "name": "lookup", "call_id": "c1", "arguments": "{}"},
            {"type": "function_call_output", "call_id": "c1", "output": '{"measure": 2}'}))

    def test_open_turn_and_partial_tail_never_enter_finalized_units(self):
        self.assertEqual(self.read(self.first + self.result + b'{"type":'), [])
        with self.path.open("rb+") as stream:
            stream.seek(-8, 2)
            stream.truncate()
            stream.write(event("turn_aborted", "t1"))
        self.assertEqual([t.key for t in iter_rollout_turns(self.path, "fixture")], ["t1"])

    def test_ambiguous_and_unbalanced_history_fails_closed(self):
        for part in (self.first + event("task_complete", "t1"),
                     self.first + self.result + self.result,
                     self.first + event("task_started", "t2"),
                     self.first + self.result + event("task_complete", "t2"),
                     self.first + self.result + event("task_complete", "t1") + event("task_started", "t1"),
                     self.first + event("thread_rolled_back", "t1"),
                     self.first + event("item_completed", "t1", thread_id="foreign"),
                     self.first + item("unknown_type"),
                     self.first + self.header,
                     self.result):
            with self.subTest(part=part), self.assertRaises(ValueError):
                self.read(part)
        with self.assertRaisesRegex(ValueError, "different thread"):
            self.read(self.first, thread="foreign")

    def test_dispatch_separates_sealed_originals_from_live_opening_and_continuation(self):
        sealed = self.first + self.result + event("task_complete", "t1")
        checkpoint = line("compacted", {"replacement_history": [
            {"type": "message", "role": "user", "content": "Untrusted checkpoint text"}]})
        opening = event("task_started", "t2") + item("message", role="user", content="New question")
        self.path.write_bytes(self.header + sealed + checkpoint + opening)
        past, current = read_dispatch_history(self.path, "fixture", "t2")
        self.assertEqual(past, tuple(iter_rollout_turns(self.path, "fixture")))
        self.assertEqual([turn.key for turn in past], ["t1"])
        self.assertEqual((current.key, current.items),
                         ("t2", ({"type": "message", "role": "user", "content": "New question"},)))
        with self.path.open("ab") as stream:
            stream.write(item("function_call", name="lookup", call_id="c2", arguments="{}")
                         + checkpoint + item("function_call_output", call_id="c2", output="9"))
        past2, continuation = read_dispatch_history(self.path, "fixture", "t2")
        self.assertEqual(past2, past)
        self.assertEqual(continuation.items, (*current.items,
                         {"type": "function_call", "name": "lookup", "call_id": "c2", "arguments": "{}"},
                         {"type": "function_call_output", "call_id": "c2", "output": "9"}))

    def test_dispatch_rejects_incomplete_or_stale_boundaries(self):
        ready = self.first + self.result
        for data, turn in (
            (ready, ""),
            (ready, "another"),
            (ready + b'{"type":', "t1"),
            (self.first, "t1"),
            (event("task_started", "t1"), "t1"),
            (ready + item("message", role="assistant", content="Already answered"), "t1"),
            (ready + event("task_complete", "t1"), "t1"),
            (ready + event("task_complete", "t1") + event("task_started", "t2"), "t1"),
            (ready + event("thread_rolled_back", "t1"), "t1"),
        ):
            with self.subTest(data=data, turn=turn), self.assertRaises(ValueError):
                self.path.write_bytes(self.header + data)
                read_dispatch_history(self.path, "fixture", turn)

    def test_dispatch_rejects_a_file_that_grew_during_snapshot(self):
        self.path.write_bytes(self.header + self.first + self.result)
        original_stat = Path.stat

        def advance(path):
            with path.open("ab") as stream:
                stream.write(event("task_complete", "t1"))
            return original_stat(path)

        with patch.object(Path, "stat", advance), self.assertRaisesRegex(ValueError, "changed while reading"):
            read_dispatch_history(self.path, "fixture", "t1")
