"""Exercise native compaction controls with an isolated room and a loopback provider."""

import asyncio
from contextlib import contextmanager
import json
import os
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from lantern.codex_session import run_turn
from lantern.rolling_gateway import NativeTrialHistory, RollingArm
from lantern.transport import MODEL, OpenRouterGateway
from test_codex_smoke import reply


@unittest.skipUnless(os.environ.get("LANTERN_TEST_CODEX") == "1", "requires native Codex")
class RollingNativeTests(unittest.TestCase):
    def test_real_checkpoint_then_rolling_tool_continuation_and_resume(self):
        tool = {"name": "chess_analyze", "description": "Look up the test reading.",
                "inputSchema": {"type": "object"}}
        persona = "Synthetic rolling trial persona."
        original, summary = "Original reading MICA-27.", "CHECKPOINT-ONLY-SCARLET."
        requests, admissions, executions, thread_ids = [], [], [], []

        @contextmanager
        def provider(body, _headers):
            request = json.loads(body)
            requests.append((turn, request))
            number = len(requests)
            if turn == 2 and not any(i.get("call_id") == "call_reading" for i in request["input"]):
                output = {"type": "function_call", "status": "completed", "id": "fc_reading",
                          "call_id": "call_reading", "name": tool["name"], "arguments": "{}"}
            else:
                text = original if turn == 0 else ("Recorded." if request["tools"] else summary)
                output = {"type": "message", "role": "assistant", "id": f"msg_test_{number}", "status": "completed",
                          "content": [{"type": "output_text", "text": text}]}
            yield reply(number, output, input_tokens=5500 if turn == 0 else 100)

        def reserve(_prepared, *, rolling_context=None):
            if rolling_context is not None:
                admissions.append(rolling_context)
            return 1

        def dispatch(call_id, name, _args):
            executions.append((call_id, name))
            return {"reading": "COBALT-91"}

        with TemporaryDirectory() as tmp:
            state = Path(tmp).resolve()
            home, work = state / "codex", state / "work"
            home.mkdir()
            work.mkdir()
            tid = None
            for turn, threshold in enumerate((16000, 4200, 16000, 16000)):
                (home / "config.toml").write_text(f"model_auto_compact_token_limit = {threshold}\n", encoding="utf-8")
                bound = NativeTrialHistory(home, persona)
                arm = RollingArm(history_source=bound, mode="max_fit", window_tokens=100000) if turn == 2 else None
                with OpenRouterGateway("fixture", route="fastest", tools=[tool], reserve=reserve, settle=lambda *_: None,
                        observe=lambda *_: None, unregistered=lambda *_: None, resuming=tid is not None,
                        trial_rolling=arm, open_upstream=provider) as gate:
                    result = asyncio.run(run_turn(
                        codex_bin=os.environ.get("LANTERN_CODEX_BIN") or shutil.which("codex"),
                        codex_home=home, workspace=work, model=MODEL, provider="lantern", persona=persona,
                        prompt=f"Collect test measurement {turn}.", tools=[tool], dispatch=dispatch, thread_id=tid,
                        base_url=gate.base_url, env={"LANTERN_GATEWAY_TOKEN": gate.token}, timeout=28,
                        on_turn_started=bound.on_turn_started))
                tid = result.thread_id
                thread_ids.append(tid)

        self.assertEqual(len(set(thread_ids)), 1)
        self.assertEqual([(index, bool(r["tools"])) for index, r in requests],
                         [(0, True), (1, False), (1, True), (2, True), (2, True), (3, True)])
        self.assertIn(summary, json.dumps(requests[2][1]["input"]))
        for _, req in requests[3:5]:
            encoded = json.dumps(req["input"])
            self.assertIn(original, encoded)
            self.assertIn(persona, encoded)
            self.assertIn("Collect test measurement 2.", encoded)
            self.assertNotIn(summary, encoded)
            self.assertNotIn("internal_chat_message_metadata_passthrough", encoded)
        self.assertNotIn("COBALT-91", json.dumps(requests[3][1]["input"]))
        self.assertIn("COBALT-91", json.dumps(requests[4][1]["input"]))
        self.assertEqual(executions, [("call_reading", tool["name"])])
        self.assertEqual([r["mode"] for r in admissions], ["max_fit", "max_fit"])
        self.assertEqual(admissions[1]["previous_newest"], admissions[0]["newest_ref"])
        self.assertIn("COBALT-91", json.dumps(requests[5][1]["input"]))

    def test_resume_above_control_threshold_preserves_original_until_compaction_restored(self):
        tool = {"name": "chess_analyze", "description": "Chess", "inputSchema": {"type": "object"}}
        prompts = ["Record the measurement.", "Recall the measurement.", "Continue after the switch."]
        marker = "The original reading was MICA-27."
        summary = "Checkpoint from the synthetic provider."
        pressure = 5500
        requests, lifecycle = [], []

        @contextmanager
        def provider(body, headers):
            request = json.loads(body)
            requests.append(request)
            serial = len(requests)
            ordinary = bool(request["tools"])
            text = marker if serial == 1 else ("Acknowledged." if ordinary else summary)
            item = {"type": "message", "role": "assistant", "id": f"msg_{serial}", "status": "completed",
                    "content": [{"type": "output_text", "text": text}]}
            # Both pre-switch turns report identical pressure above the control threshold.
            yield reply(serial, item, input_tokens=pressure if serial <= 2 and ordinary else 100)

        with TemporaryDirectory() as tmp, patch("lantern.transport._open_upstream", provider):
            state = Path(tmp).resolve()
            home, work = state / "codex", state / "work"
            home.mkdir()
            work.mkdir()
            tid = None
            for turn, threshold in enumerate((16000, 16000, 4200)):
                (home / "config.toml").write_text(f"model_auto_compact_token_limit = {threshold}\n",
                                                  encoding="utf-8")
                with OpenRouterGateway("fixture", route="fastest", tools=[tool], reserve=lambda _: 1,
                        settle=lambda *_: None, observe=lambda *_: None, unregistered=lambda *_: None,
                        resuming=tid is not None) as gate:
                    result = asyncio.run(run_turn(
                        codex_bin=os.environ.get("LANTERN_CODEX_BIN") or shutil.which("codex"),
                        codex_home=home, workspace=work, model=MODEL, provider="lantern", persona="Test.",
                        prompt=prompts[turn], tools=[tool], dispatch=lambda *_: {}, thread_id=tid,
                        base_url=gate.base_url, env={"LANTERN_GATEWAY_TOKEN": gate.token}, timeout=28,
                        on_compaction=lambda _thread, _item, phase, _at: lifecycle.append(phase)))
                if tid:
                    self.assertEqual(result.thread_id, tid)
                tid = result.thread_id
                if turn < 2:
                    self.assertEqual([bool(r["tools"]) for r in requests], [True] * (turn + 1))
                    self.assertEqual(lifecycle, [])
            self.assertIn(marker, json.dumps(requests[1]["input"]))
            self.assertEqual([bool(r["tools"]) for r in requests], [True, True, False, True])
            self.assertEqual(lifecycle, ["started", "completed"])
            self.assertIn(summary, json.dumps(requests[-1]["input"]))
