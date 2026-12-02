import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from lantern.codex_session import BASE_INSTRUCTIONS
from lantern.compaction_annotations import CompactionNotice
from lantern.rolling_catalog import CARRIER_EFFECTIVE_WINDOW
from lantern.rolling_history import iter_rollout_turns, read_dispatch_history, read_dispatch_sources
from lantern.rolling_window import RollingNativeWindowError


# Exact thread-creation text from the release used by the long-lived room.
ROOM_BASE_515CE88 = (
    "You are Lantern, an agent in a conversation with your operator. "
    "Your persona follows in the developer instructions. Use the tools registered for this turn. "
    "GPT-6 Luna screens each proposed tool call and periodically reviews your conversation. "
    "Give a brief public rationale for the exact action. Claude 3 Opus decides flagged cases. "
    "Use consult_opus when available to ask for guidance. Its research field records any "
    "lookups Opus actually made in Wikipedia or Crossref. Each decision applies only to the "
    "action reviewed. If held or denied, explain the outcome and respect the decision. "
    "Codex saves this conversation for resumption. Use workspace_write for persistent "
    "notes and source files when that tool is registered. Only report an external action "
    "as complete when a tool has confirmed it. Use the supplied chess tool "
    "when the operator requests an engine analysis, then interpret its actual result. "
    "When message_operator is available, use it for a useful interim update. "
    "The operator can add a message while you work. Take it into account when it arrives. "
    "Give the operator a final answer in ordinary text."
)


def line(kind, payload, **fields):
    return (json.dumps({"type": kind, "payload": payload, **fields}) + "\n").encode()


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

    def test_model_view_uses_only_outer_tool_result_limits_and_keeps_originals(self):
        original = {"type": "function_call_output", "call_id": "c1", "output": "complete result"}
        result = line("response_item", original, metadata={"fallback_token_limit_override": 0})
        # A checkpoint can remove model-only records from this same turn.
        checkpoint = (item("message", role="assistant", content="Summary")
                      + line("token_usage_record", {"thread_id": "fixture", "turn_id": "t1", "response_id": "sum"})
                      + line("compacted", {"compaction_response_id": "sum"}))
        # The tool itself can return arbitrary JSON, including a claimed limit.
        embedded = '{"metadata":{"fallback_token_limit_override":3}}'
        legacy = item("function_call_output", call_id="c2", output=embedded)
        large_output = "a" * 6000 + "middle" + "z" * 6000
        current = (event("task_started", "t2") + item("message", role="user", content="Next")
                   + item("function_call", name="lookup", call_id="c2", arguments="{}") + legacy
                   + item("function_call", name="lookup", call_id="c3", arguments="{}")
                   + line("response_item", {"type": "function_call_output", "call_id": "c3", "output": large_output},
                          metadata={"fallback_token_limit_override": 3000}))
        self.path.write_bytes(self.header + self.first + result + checkpoint + event("task_complete", "t1") + current)
        (first,), second = read_dispatch_history(self.path, "fixture", "t2")
        self.assertEqual(first.tool_output_limits, {3: 0})
        self.assertEqual(second.tool_output_limits, {5: 3000})
        self.assertEqual(first.items[-1], original)
        self.assertEqual(second.items[2]["output"], embedded)
        self.assertEqual(tuple(first.model_items()), (*first.items[:2], {**original, "output": "…4 tokens truncated…"}))
        projected = tuple(second.model_items())
        self.assertEqual(projected[:4], second.items[:4])
        self.assertEqual(projected[-1]["output"], "a" * 6000 + "…2 tokens truncated…" + "z" * 6000)
        self.assertEqual(first.items[-1], original)
        self.assertEqual(second.items[-1]["output"], large_output)

    def test_native_tool_result_limit_validation(self):
        output = {"type": "function_call_output", "call_id": "c1", "output": "ok"}
        for metadata in (None, {}, {"fallback_token_limit_override": None}):
            with self.subTest(metadata=metadata):
                t, = self.read(self.first + line("response_item", output, metadata=metadata)
                               + event("task_complete", "t1"))
                self.assertEqual(t.tool_output_limits, {})
                self.assertEqual(tuple(t.model_items()), t.items)
        invalid = [{"fallback_token_limit_override": value} for value in (-1, True, 1.5, "3000", 2**64)]
        for metadata in [[], True, *invalid]:
            with self.subTest(metadata=metadata), self.assertRaisesRegex(ValueError, "native tool result"):
                self.read(self.first + line("response_item", output, metadata=metadata) + event("task_complete", "t1"))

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

    def test_pinned_dispatch_checks_only_the_active_native_window(self):
        header = line("session_meta", {"id": "fixture", "base_instructions": {"text": BASE_INSTRUCTIONS}})
        legacy = self.first + self.result + event("task_complete", "t1")
        instructions = item("message", role="developer", id="persona", content=[{"type": "input_text", "text": "P"}],
                            internal_chat_message_metadata_passthrough={
                                "content_item_kinds": ["generic.developer_instructions"],
                                "content_item_metadata": [{"provenance": {"type": "developer_instructions"}}]})
        ready = instructions + item("message", role="user", content="Current input")
        for fields in ({}, {"model_context_window": 258400}, {"model_context_window": str(CARRIER_EFFECTIVE_WINDOW)}):
            with self.subTest(fields=fields):
                self.path.write_bytes(header + legacy + event("task_started", "t2", **fields) + ready)
                # The compaction control and parallel comparison keep their native window.
                ordinary = read_dispatch_sources(self.path, "fixture", "t2", persona="P")
                self.assertEqual(ordinary.current.key, "t2")
                with self.assertRaises(RollingNativeWindowError) as raised:
                    read_dispatch_sources(self.path, "fixture", "t2", persona="P",
                                          expected_window=CARRIER_EFFECTIVE_WINDOW)
                self.assertEqual(raised.exception.code, "rolling_native_window")
                self.assertIn(f"{CARRIER_EFFECTIVE_WINDOW:,}", str(raised.exception))
                self.assertNotIn("Current input", str(raised.exception))
        self.path.write_bytes(header + legacy + event("task_started", "t2", model_context_window=CARRIER_EFFECTIVE_WINDOW)
                              + ready)
        pinned = read_dispatch_sources(self.path, "fixture", "t2", persona="P", expected_window=CARRIER_EFFECTIVE_WINDOW)
        self.assertEqual(pinned, ordinary)

    def test_dispatch_rejects_a_file_that_grew_during_snapshot(self):
        self.path.write_bytes(self.header + self.first + self.result)
        original_stat = Path.stat

        def advance(path):
            with path.open("ab") as stream:
                stream.write(event("task_complete", "t1"))
            return original_stat(path)

        with patch.object(Path, "stat", advance), self.assertRaisesRegex(ValueError, "changed while reading"):
            read_dispatch_history(self.path, "fixture", "t1")

    def test_compaction_removes_only_its_own_receipted_model_output(self):
        def usage(response):
            return line("token_usage_record", {"thread_id": "fixture", "turn_id": "t1", "response_id": response})

        before = (self.first + self.result
                  + event("item_completed", "t1", item={"type": "AgentMessage", "id": "visible"})
                  + item("message", role="assistant", id="visible", content="Shared wording"))
        generated = (item("reasoning", summary=[{"text": "checkpoint reasoning"}])
                     + item("message", role="assistant", id="summary", content="Shared wording") + usage("checkpoint"))
        marker = line("compacted", {"compaction_response_id": "checkpoint", "replacement_history": []})
        tail = item("message", role="user", content="Continue")
        self.path.write_bytes(self.header + before + usage("ordinary") + generated + marker + tail)
        _, current = read_dispatch_history(self.path, "fixture", "t1")
        self.assertEqual([i.get("id") for i in current.items], [None, None, None, "visible", None])
        # A missing ordinary receipt must never drop its independently visible answer.
        self.path.write_bytes(self.header + before + generated + marker + tail)
        with self.assertRaisesRegex(ValueError, "model-only"):
            read_dispatch_history(self.path, "fixture", "t1")
        self.path.write_bytes(self.header + before + usage("ordinary") + generated
                              + line("compacted", {"compaction_response_id": "other"}) + tail)
        with self.assertRaisesRegex(ValueError, "Cannot isolate"):
            read_dispatch_history(self.path, "fixture", "t1")

    def test_room_notices_follow_original_boundaries_across_empty_checkpoint_turns(self):
        at = "2026-11-27T18:20:51.000000+00:00"
        backfill = CompactionNotice(at, "annotation:17", "Historical annotation", "Recorded later.",
                                    checkpoint_key="time:" + at)
        live = CompactionNotice(at, "room:1042", "Service", "Compaction completed.", item_id="rpc-2")
        missing = CompactionNotice(at, "room:1200", "Service", "Later compaction.", item_id="rpc-later")
        head = line("session_meta", {"id": "fixture", "base_instructions": {"text": BASE_INSTRUCTIONS}})
        persona = item("message", role="developer", id="instructions", content=[{"type": "input_text", "text": "P"}],
                       internal_chat_message_metadata_passthrough={
                           "content_item_kinds": ["generic.developer_instructions"],
                           "content_item_metadata": [{"provenance": {"type": "developer_instructions"}}]})
        checkpoint = json.dumps({"type": "compacted", "timestamp": "2026-11-27T18:20:51Z",
                                 "payload": {"replacement_history": ["never emitted"]}}).encode() + b"\n"
        completed = event("item_completed", "t2", item={"type": "ContextCompaction", "id": "rpc-2"})
        # A standalone restoration checkpoint reports completion before it
        # seals the summary and leaves no raw items of its own.
        self.path.write_bytes(head + self.first + self.result + checkpoint + checkpoint
            + item("message", role="assistant", content="First reply.") + event("task_complete", "t1")
            + event("task_started", "t2") + item("message", role="assistant", content="Summary.")
            + line("token_usage_record", {"thread_id": "fixture", "turn_id": "t2", "response_id": "summary"})
            + completed + line("compacted", {"compaction_response_id": "summary"})
            + completed + event("task_complete", "t2")
            + event("task_started", "t3") + persona + item("message", role="user", content="Continue."))
        evidence = read_dispatch_sources(self.path, "fixture", "t3", persona="P", notices=(backfill, live, missing))
        prior, = evidence.sealed
        self.assertEqual(prior.notices_after, {3: ("[Historical annotation, annotation:17] Recorded later.",)})
        self.assertEqual(len(prior.items), 4)
        self.assertEqual(evidence.current.notices_after, {0: ("[Service, room:1042] Compaction completed.",)})
        self.assertEqual(len(evidence.current.items), 1)

    def test_native_scaffolding_comes_from_verified_header_and_recorded_persona(self):
        first = line("session_meta", {"id": "fixture", "base_instructions": {"text": BASE_INSTRUCTIONS}})
        parts = [{"type": "input_text", "text": "Trial persona."}, {"type": "input_text", "text": "Harness limits."}]
        meta = {"content_item_kinds": ["generic.developer_instructions", "permissions.instructions"],
                "content_item_metadata": [{"provenance": {"type": "developer_instructions"}},
                                          {"provenance": {"type": "harness", "hook": False}}]}

        def store(header, metadata):
            self.path.write_bytes(header + event("task_started", "t1") + item(
                "message", role="developer", id="persona", content=parts,
                internal_chat_message_metadata_passthrough=metadata)
                + item("message", role="user", content="Question"))

        store(first, meta)
        src = read_dispatch_sources(self.path, "fixture", "t1", persona="Trial persona.")
        self.assertEqual(src.trusted_scaffold[1]["content"], parts)
        self.assertEqual(src.trusted_scaffold[0]["content"][0]["text"], BASE_INSTRUCTIONS)
        self.assertNotIn("internal_chat_message_metadata_passthrough", src.trusted_scaffold[1])
        with self.assertRaisesRegex(ValueError, "persona"):
            read_dispatch_sources(self.path, "fixture", "t1", persona="Different persona")
        old = line("session_meta", {"id": "fixture", "base_instructions": {"text": ROOM_BASE_515CE88}})
        store(old, meta)
        resumed = read_dispatch_sources(self.path, "fixture", "t1", persona="Trial persona.")
        self.assertEqual(resumed.trusted_scaffold, src.trusted_scaffold)
        altered = line("session_meta", {"id": "fixture", "base_instructions": {"text": ROOM_BASE_515CE88 + " "}})
        store(altered, meta)
        with self.assertRaisesRegex(ValueError, "base instructions"):
            read_dispatch_sources(self.path, "fixture", "t1", persona="Trial persona.")
        store(first, meta)
        question = item("message", role="user", content="Question")
        prefix = self.path.read_bytes()[:-len(question)]
        def refresh(provenance):
            self.path.write_bytes(prefix + item("message", role="developer", id="skills-update",
                content=[{"type":"input_text","text":"Refreshed skills."}],
                internal_chat_message_metadata_passthrough={
                    "content_item_kinds":["host_skills.instructions"],
                    "content_item_metadata":[{"provenance":provenance}]}) + question)
        refresh({"type":"skills"})
        src = read_dispatch_sources(self.path, "fixture", "t1", persona="Trial persona.")
        self.assertEqual([i["content"][0]["text"] for i in src.trusted_scaffold],
                         [BASE_INSTRUCTIONS, "Trial persona.", "Refreshed skills."])
        for provenance in ({"type":"user"}, {"type":"skills", "hook":True}):
            refresh(provenance)
            with self.assertRaisesRegex(ValueError, "privileged content"):
                read_dispatch_sources(self.path, "fixture", "t1", persona="Trial persona.")
        meta["content_item_metadata"][1]["provenance"]["type"] = "user"
        store(first, meta)
        with self.assertRaisesRegex(ValueError, "privileged content"):
            read_dispatch_sources(self.path, "fixture", "t1", persona="Trial persona.")
        store(self.header, meta)
        with self.assertRaisesRegex(ValueError, "base instructions"):
            read_dispatch_sources(self.path, "fixture", "t1", persona="Trial persona.")
