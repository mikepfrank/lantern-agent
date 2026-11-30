"""Opt-in real Codex test of room policy changes with local provider stand-ins."""

import asyncio
from collections import Counter, defaultdict
from contextlib import closing, contextmanager, redirect_stderr
from io import StringIO
from itertools import count
import json
import os
from pathlib import Path
import shutil
import sqlite3
from tempfile import TemporaryDirectory
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from lantern.__main__ import main
from lantern.chat_worker import process_batch
from lantern.diagnostics import read_diagnostics
from lantern.room_trial_shadow import RoomTrialShadow
from lantern.trial_identity import POLICIES, TrialIdentity
from test_codex_smoke import reply


@unittest.skipUnless(os.environ.get("LANTERN_TEST_CODEX") == "1", "opt in with LANTERN_TEST_CODEX=1")
class NativeRoomPolicyTrial(unittest.TestCase):
    def setUp(self):
        binary = os.environ.get("LANTERN_CODEX_BIN") or shutil.which("codex")
        self.assertTrue(binary, "Cannot find native Codex")
        self.state = Path(self.enterContext(TemporaryDirectory(prefix="lantern-room-policy-"))).resolve()
        self.args = SimpleNamespace(command="worker", state=self.state, codex=binary, persona=None,
                                    route="fastest", private_lightsail_cli=True, heritage_dir=None, heartbeat_minutes=60)
        self.output = StringIO()
        self.enterContext(patch.dict(os.environ, OPENROUTER_API_KEY="offline", OPENAI_API_KEY="offline",
                                     ANTHROPIC_API_KEY="offline"))
        self.enterContext(patch("lantern.luna.Luna.screen",
                                return_value={"escalate": False, "summary": "Local test.", "evidence": ""}))
        self.enterContext(patch("lantern.review_vendors.request_json", side_effect=AssertionError("Unexpected vendor call")))

    def run_fixture(self, serve, provider):
        with patch("lantern.__main__.serve", serve), patch("lantern.transport._open_upstream", provider), \
             redirect_stderr(self.output):
            try:
                asyncio.run(main(self.args))
            finally:
                for thread in threading.enumerate():
                    if thread.name == "lantern-settlement":
                        thread.join(timeout=10)

    def test_local_rolling_overflow_identifies_the_limit_in_the_room(self):
        async def run_room(_, chat, turn, route, **options):
            options["on_start"]()
            chat.submit("/context batched")
            chat.submit("private test input")
            batch = chat.claim(include_scheduled=False)
            await process_batch(chat, batch, turn, route)
            notice = chat.events()[-1]
            self.assertEqual(notice.role, "system")
            self.assertIn("Rolling context limit reached.", notice.text)
            self.assertIn("32,768 reserved for output", notice.text)
            self.assertIn("before dispatch to Qwen", notice.text)
            self.assertNotIn("private test input", notice.text)
            events = read_diagnostics(self.state, {"batch_id": batch.id})["records"]
            self.assertIn("rolling_input_limit", [event.get("outcome_code") for event in events])

        def unexpected_upstream(*args):
            self.fail("A local capacity error proceeded to the provider")

        with patch.dict(os.environ, LANTERN_TRIAL_WINDOW_TOKENS="32769"):
            self.run_fixture(run_room, unexpected_upstream)

    def test_selected_contexts_shadow_isolation_and_return_to_normal(self):
        state = self.state
        requests = defaultdict(list)
        response_ids = count(1)
        identities = {}
        observers = []
        thread_ids = []
        turns = (
            ("pinned-compaction", "compaction", "compaction", "compaction"),
            ("pinned-max-fit", "max-fit", "max_fit", "max_fit"),
            ("enable-parallel", "parallel", "parallel", "max_fit"),
            ("keep-speaker", None, "parallel", "max_fit"),
            ("choose-batched", "batched", "parallel", "batched"),
            ("choose-compaction", "compaction", "parallel", "compaction"),
            ("return-to-single", "single", "compaction", "compaction"),
            ("pinned-batched", "batched", "batched", "batched"),
            ("off", "off", "off", "compaction"),
        )
        phase, mode, speaker = None, None, None

        def capture_observer(instance, *args, **kwargs):
            original_init(instance, *args, **kwargs)
            observers.append(instance)

        original_init = RoomTrialShadow.__init__

        @contextmanager
        def local_provider(body, headers):
            wire = json.loads(body)
            identity = identities.get(wire.get("session_id"))
            arm = identity.policy if identity else "off"
            if identity:
                self.assertTrue(wire["instructions"].startswith(identity.marker + "\n\n"))
            if phase == "off":
                self.assertFalse(wire.get("session_id", "").startswith("lantern-trial-"))
            requests[phase].append((arm, wire))
            serial = next(response_ids)
            control_output = any(i.get("type") == "function_call_output" and i.get("call_id") == "control_call"
                                 for i in wire["input"])
            hidden = mode == "parallel" and arm != speaker
            hidden_tool = hidden and arm == next(p for p in POLICIES if p != speaker)
            visible_tool = not hidden and phase == "enable-parallel" and not control_output
            if hidden_tool or visible_tool:
                item = {"type": "function_call", "id": f"fc_{serial}", "status": "completed",
                        "call_id": "control_call" if visible_tool else f"shadow_call_{serial}", "name": "message_operator",
                        "arguments": json.dumps({"text": "Control progress." if visible_tool else "Shadow tool text.",
                                                 "rationale": "Report progress to the room."})}
            else:
                text = "Shadow proposed reply." if hidden else f"Finished {phase}."
                item = {"type": "message", "id": f"msg_{serial}", "status": "completed", "role": "assistant",
                        "content": [{"type": "output_text", "text": text}]}
            yield reply(serial, item, provider="Test provider")

        async def run_room(_, chat, turn, route, **options):
            nonlocal phase, mode, speaker
            options["on_start"]()
            for phase, command, mode, speaker in turns:
                if command:
                    chat.submit("/context " + command)
                chat.submit(f"Please run fixture {phase}.")
                batch = chat.claim(include_scheduled=False)
                selection = batch.context_trial
                self.assertEqual((selection.mode, selection.speaker), (mode, speaker))
                for policy in POLICIES:
                    identity = TrialIdentity(selection.scope, policy)
                    identities[identity.session_id] = identity
                await process_batch(chat, batch, turn, route)
                events = chat.events()
                self.assertTrue(any(e.role == "lantern" and e.text == f"Finished {phase}." for e in events),
                                ([(e.role, e.text) for e in events[-4:]], self.output.getvalue()[-3000:]))
                thread_ids.append(chat.status()["thread_id"])
                if mode == "parallel":
                    self.assertEqual(len(observers), 1)
                    self.assertTrue(await asyncio.to_thread(observers[0].wait, 15), "Shadow requests did not settle")
            texts = [e.text for e in chat.events()]
            self.assertEqual(texts.count("Control progress."), 1)
            self.assertFalse(any("Shadow " in text for text in texts))

        with patch.object(RoomTrialShadow, "__init__", capture_observer):
            self.run_fixture(run_room, local_provider)
        self.assertTrue(thread_ids[0])
        self.assertEqual(len(set(thread_ids)), 1)
        for phase, _, mode, speaker in turns:
            actual = Counter(arm for arm, _ in requests[phase])
            if mode == "parallel":
                self.assertEqual(actual, dict.fromkeys(POLICIES, 2 if phase == "enable-parallel" else 1))
            else:
                self.assertEqual(actual, {"off" if mode == "off" else speaker: 1})
        continued = requests["off"][0][1]["input"]
        for phase, _, _, _ in turns[:-1]:
            self.assertIn(f"Finished {phase}.", json.dumps(continued))
        self.assertNotIn("Shadow ", json.dumps(continued))
        manifest, = (state / "rolling-trials").glob("*/receipts.json")
        steps = json.loads(manifest.read_text())["steps"]
        self.assertEqual([step["speaker"] for step in steps], ["max_fit", "max_fit", "max_fit", "batched", "compaction"])
        accounted = {}
        for arm in ("room", *POLICIES):
            path = (state if arm == "room" else manifest.parent / arm) / "usage.sqlite"
            with closing(sqlite3.connect(path)) as db:
                accounted[arm] = {row[0] for row in db.execute("SELECT id FROM requests WHERE actual > 0")}
        self.assertEqual(len(accounted["room"]), len(turns) + 1)
        for arm in POLICIES:
            shadow_ids = {step[arm] for step in steps if step["speaker"] != arm}
            visible_ids = {step[arm] for step in steps if step["speaker"] == arm}
            self.assertEqual(shadow_ids, accounted[arm])
            self.assertTrue(visible_ids.issubset(accounted["room"]))
        self.assertEqual(len(set.union(*accounted.values())), len(turns) + 1 + len(steps) * 2)

    def test_hidden_native_checkpoint_is_charged_to_compaction_only(self):
        home = self.state / "codex"
        home.mkdir()
        (home / "config.toml").write_text("model_auto_compact_token_limit = 95000\n", encoding="utf-8")
        original, summary = "The telescope read LILAC-89.", "Private control checkpoint: SEPIA-33."
        identities, calls = {}, defaultdict(list)
        serials = count(1)

        @contextmanager
        def provider(body, _headers):
            wire = json.loads(body)
            arm = identities[wire["session_id"]]
            calls[arm].append(wire)
            first = len(calls[arm]) == 1
            tokens, cost, text = 100, 0.00001, "Private comparison answer."
            if not wire["tools"]:
                tokens, cost, text = 120, 0.001234, summary
            elif arm == "compaction" and first:
                tokens = 105000
            elif arm == "max_fit":
                text = original if first else "Recorded."
            serial = next(serials)
            item = {"type": "message", "id": f"msg_{serial}", "status": "completed", "role": "assistant",
                    "content": [{"type": "output_text", "text": text}]}
            yield reply(serial, item, provider="Test provider", input_tokens=tokens, cost=cost)

        async def room(_, chat, turn, route, **options):
            options["on_start"]()
            chat.submit("/context max-fit")
            chat.submit("/context parallel")
            for prompt in ("Take the reading.", "Recall the reading."):
                chat.submit(prompt)
                batch = chat.claim(include_scheduled=False)
                for arm in POLICIES:
                    identities[TrialIdentity(batch.context_trial.scope, arm).session_id] = arm
                await process_batch(chat, batch, turn, route)
            events = chat.events()
            self.assertEqual([e.text for e in events if e.role == "lantern"], [original, "Recorded."],
                             self.output.getvalue()[-3000:])
            self.assertIsNone(chat.latest_compaction(chat.status()["thread_id"]))

        self.run_fixture(room, provider)
        self.assertEqual([bool(w["tools"]) for w in calls["compaction"]], [True, False, True])
        self.assertIn(summary, json.dumps(calls["compaction"][-1]["input"]))
        self.assertIn(original, json.dumps(calls["max_fit"][-1]["input"]))
        self.assertNotIn(summary, json.dumps(calls["max_fit"][-1]["input"]))
        sql = """SELECT c.request_kind,d.input_tokens,m.reported_cost_usd,c.trial_carrier_usage
                 FROM request_context c JOIN request_details d ON d.id=c.request_id
                 JOIN request_metrics m USING(request_id) ORDER BY d.rowid"""
        with closing(sqlite3.connect(self.state / "usage.sqlite")) as db:
            self.assertEqual(db.execute(sql).fetchall(), [("tool_enabled", 100, "0.00001", "measured")] * 2)
        observer, = (self.state / "rolling-trials").glob("*/compaction/usage.sqlite")
        with closing(sqlite3.connect(observer)) as db:
            self.assertEqual(db.execute(sql).fetchall(), [
                ("tool_enabled", 105000, "0.00001", None), ("native_compaction", 120, "0.001234", None),
                ("tool_enabled", 100, "0.00001", None)])
