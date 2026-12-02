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

from lantern.codex_session import BASE_INSTRUCTIONS, needs_native_restore, run_turn
from lantern.rolling_gateway import NativeTrialHistory, RollingArm
from lantern.rolling_history import iter_rollout_turns
from lantern.thread_upgrade import _room_rollout
from lantern.transport import MAX_OUTPUT_TOKENS, MODEL, OpenRouterGateway, _prepare
from lantern.trial_identity import TrialIdentity
from test_codex_smoke import reply
from test_rolling_history import ROOM_BASE_515CE88


@unittest.skipUnless(os.environ.get("LANTERN_TEST_CODEX") == "1", "requires native Codex")
class RollingNativeTests(unittest.TestCase):
    def test_pinned_rolling_continues_past_native_cap_and_restores_compaction(self):
        tool = {"name": "harness_logs", "description": "Read synthetic log entries.",
                "inputSchema": {"type": "object"}}
        rolling_window = 258400
        # Turn 485 crossed Codex's fallback 244,800-token auto-compaction threshold
        # after a tool call even though its prepared rolling request fit.
        pressure = 246000
        requests, admissions, windows, compactions, calls = [], [], {}, [], []

        @contextmanager
        def provider(body, _headers):
            request = json.loads(body)
            ordinary = bool(request["tools"])
            requests.append((mode, ordinary))
            serial = len(requests)
            if mode != "compaction" and not any(i.get("call_id") == mode for i in request["input"]):
                item = {"type": "function_call", "name": tool["name"], "id": f"fc_{serial}",
                        "status": "completed", "call_id": mode, "arguments": "{}"}
            else:
                text = "Recorded." if ordinary else "Synthetic checkpoint."
                item = {"type": "message", "role": "assistant", "id": f"msg_{serial}", "status": "completed",
                        "content": [{"type": "output_text", "text": text}]}
            yield reply(serial, item, input_tokens=pressure if mode != "compaction" else 100)

        def reserve(_prepared, *, rolling_context=None):
            if rolling_context is not None:
                admissions.append((rolling_context["mode"], rolling_context["input_budget_tokens"],
                                   rolling_context["output_budget_tokens"]))
            return 1

        def dispatch(call_id, _name, _args):
            calls.append(call_id)
            return {"ok": True}

        with TemporaryDirectory() as tmp:
            home, work = Path(tmp) / "home", Path(tmp) / "work"
            home.mkdir()
            work.mkdir()
            tid = None
            for mode in ("max_fit", "batched", "compaction"):
                bound = NativeTrialHistory(home, "Synthetic rolling trial.")
                arm = None if mode == "compaction" else RollingArm(
                    history_source=bound, mode=mode, batch_size=4 if mode == "batched" else 1,
                    window_tokens=rolling_window)
                windows[mode] = []
                with OpenRouterGateway("fixture", route="fastest", tools=[tool], reserve=reserve,
                        settle=lambda *_: None, observe=lambda *_: None, unregistered=lambda *_: None,
                        resuming=tid is not None, trial_rolling=arm, long_native_history=True,
                        open_upstream=provider) as gate:
                    result = asyncio.run(run_turn(
                        codex_bin=os.environ.get("LANTERN_CODEX_BIN") or shutil.which("codex"),
                        codex_home=home, workspace=work, model=MODEL, provider="lantern", persona=bound.persona,
                        prompt=f"Continue in {mode}.", tools=[tool], dispatch=dispatch, thread_id=tid,
                        base_url=gate.base_url, env={"LANTERN_GATEWAY_TOKEN": gate.token}, timeout=28,
                        rolling_input=arm is not None, on_turn_started=bound.on_turn_started,
                        on_context_window=lambda _thread, n: windows[mode].append(n),
                        on_compaction=lambda _thread, _item, phase, _at: compactions.append((mode, phase))))
                    gate.assert_turn_complete()
                if tid is not None:
                    self.assertEqual(result.thread_id, tid)
                tid = result.thread_id
        self.assertEqual(requests, [("max_fit", True)] * 2 + [("batched", True)] * 2
                         + [("compaction", False), ("compaction", True)])
        self.assertEqual(calls, ["max_fit", "batched"])
        self.assertEqual(compactions, [("compaction", "started"), ("compaction", "completed")])
        self.assertEqual(admissions, [(mode, rolling_window - MAX_OUTPUT_TOKENS, MAX_OUTPUT_TOKENS)
                                      for mode in ("max_fit", "max_fit", "batched", "batched")])
        self.assertEqual(windows["compaction"][-1], 258400)
        for mode in ("max_fit", "batched"):
            self.assertEqual(windows[mode][-1], 2**30 * 95 // 100)

    def test_truncated_tool_results_match_native_continuations_and_survive_resume(self):
        tool = {"name": "harness_logs", "description": "Read synthetic log entries.",
                "inputSchema": {"type": "object"}}
        # At the native 3,000-token fallback, Codex retains 6,000 bytes at each end.
        result_data = {"log": "a" * 6010 + "omitted" + "b" * 6020}
        original = json.dumps(result_data)
        omitted_tokens = (len(original) - 12000 + 3) // 4
        visible = original[:6000] + f"…{omitted_tokens} tokens truncated…" + original[-6000:]
        recorded_outputs = []

        @contextmanager
        def provider(body, _headers):
            items = json.loads(body)["input"]
            outputs = [(i["call_id"], i["output"]) for i in items if i.get("type") == "function_call_output"]
            recorded_outputs.append(outputs)
            if any(call == mode for call, _ in outputs):
                item = {"type": "message", "role": "assistant", "id": f"msg_{mode}", "status": "completed",
                        "content": [{"type": "output_text", "text": "Recorded."}]}
            else:
                item = {"type": "function_call", "id": f"fc_{mode}", "call_id": mode, "name": tool["name"],
                        "arguments": "{}", "status": "completed"}
            yield reply(len(recorded_outputs), item)

        with TemporaryDirectory() as tmp:
            home, work = Path(tmp) / "codex", Path(tmp) / "work"
            home.mkdir()
            work.mkdir()
            tid = None
            for mode in ("batched", "max_fit"):
                bound = NativeTrialHistory(home, "Synthetic rolling trial.")
                arm = RollingArm(history_source=bound, mode=mode, batch_size=4 if mode == "batched" else 1,
                                 window_tokens=258400)
                with OpenRouterGateway("fixture", route="fastest", tools=[tool], reserve=lambda *_a, **_kw: 1,
                        settle=lambda *_: None, observe=lambda *_: None, unregistered=lambda *_: None,
                        resuming=tid is not None, trial_rolling=arm, long_native_history=True, open_upstream=provider) as gate:
                    result = asyncio.run(run_turn(
                        codex_bin=os.environ.get("LANTERN_CODEX_BIN") or shutil.which("codex"),
                        codex_home=home, workspace=work, model=MODEL, provider="lantern", persona=bound.persona,
                        prompt=f"Inspect the {mode} log.", tools=[tool], dispatch=lambda *_: result_data,
                        thread_id=tid, base_url=gate.base_url, env={"LANTERN_GATEWAY_TOKEN": gate.token},
                        timeout=28, on_turn_started=bound.on_turn_started, rolling_input=True))
                    gate.assert_turn_complete()
                if tid is not None:
                    self.assertEqual(result.thread_id, tid)
                tid = result.thread_id
            with _room_rollout(home, tid).open(encoding="utf-8") as rollout:
                records = (json.loads(line) for line in rollout)
                saved = [(r["payload"]["call_id"], r["payload"]["output"]) for r in records
                         if r["type"] == "response_item" and r["payload"]["type"] == "function_call_output"]
        self.assertEqual(recorded_outputs, [[], [("batched", visible)], [("batched", visible)],
                                            [("batched", visible), ("max_fit", visible)]])
        self.assertEqual(saved, [("batched", original), ("max_fit", original)])

    def test_fixed_local_checkpoint_bounds_large_native_envelopes(self):
        """Feasibility only: use fixed local replies without enabling resets on a worker."""
        tool = {"name": "fixture_lookup", "description": "Fetch the fixture reading.",
                "inputSchema": {"type": "object"}}
        prompts = [f"reading-{i}: " + "x" * 32760 for i in range(9)]
        sizes, ids, resets, calls = {}, {}, [], []
        serial = 0

        def measure(native, *args, **kwargs):
            # Measure the native envelope before gateway selection, framing and image expansion.
            if native.get("tools"):
                sizes[turn] = len(json.dumps(native, separators=(",", ":")).encode())
                messages = [i for i in native["input"] if i.get("role") == "user"]
                ids[turn] = [i["id"] for i in messages if i.get("id")]
            return _prepare(native, *args, **kwargs)

        @contextmanager
        def local_reply(body, _headers):
            nonlocal serial
            serial += 1
            req = json.loads(body)
            ordinary = bool(req["tools"])
            asking = ordinary and turn == 2 and not any(i.get("call_id") == "lookup-2" for i in req["input"])
            if asking:
                output = {"type": "function_call", "id": "fc_lookup", "call_id": "lookup-2",
                          "status": "completed", "name": tool["name"], "arguments": "{}"}
            else:
                if not ordinary:
                    resets.append(turn)
                output = {"type": "message", "role": "assistant", "id": f"msg_fixed_{serial}", "status": "completed",
                          "content": [{"type": "output_text", "text": "Done." if ordinary else "LOCAL_RESET"}]}
            yield reply(serial, output, input_tokens=5300 if ordinary and not asking else 100)

        def dispatch(call_id, name, _args):
            calls.append((call_id, name))
            return {"reading": "data" * 2048}

        with TemporaryDirectory() as tmp, patch("lantern.transport._prepare", measure):
            home, work = Path(tmp) / "codex", Path(tmp) / "work"
            home.mkdir()
            work.mkdir()
            (home / "config.toml").write_text("model_auto_compact_token_limit = 4200\n", encoding="utf-8")
            tid = None
            for turn, prompt in enumerate(prompts):
                with OpenRouterGateway("fixture", route="fastest", tools=[tool], reserve=lambda _: 1,
                        settle=lambda *_: None, observe=lambda *_: None, unregistered=lambda *_: None,
                        resuming=tid is not None, open_upstream=local_reply) as gate:
                    result = asyncio.run(run_turn(
                        codex_bin=os.environ.get("LANTERN_CODEX_BIN") or shutil.which("codex"), codex_home=home,
                        workspace=work, model=MODEL, provider="lantern", persona="Test.", prompt=prompt, tools=[tool],
                        dispatch=dispatch, thread_id=tid, base_url=gate.base_url,
                        env={"LANTERN_GATEWAY_TOKEN": gate.token}, timeout=28))
                if tid:
                    self.assertEqual(result.thread_id, tid)
                tid = result.thread_id
            originals = list(iter_rollout_turns(_room_rollout(home, tid), tid))

        self.assertEqual(calls, [("lookup-2", tool["name"])])
        self.assertEqual(set(resets), set(range(1, len(prompts))))
        self.assertEqual(len(originals), len(prompts))
        saved_ids = [next(i["id"] for i in t.items if i.get("role") == "user"
                          and i.get("content") == [{"type": "input_text", "text": prompt}])
                     for t, prompt in zip(originals, prompts)]
        self.assertEqual(len(set(saved_ids)), len(prompts))
        for turn, saved in enumerate(saved_ids):
            self.assertIn(saved, ids[turn])
        self.assertNotIn(saved_ids[0], ids[len(prompts) - 1])
        tail = [sizes[t] for t in range(len(prompts) - 4, len(prompts))]
        self.assertLess(max(tail) - min(tail), len(prompts[0]) // 2)
        self.assertLess(max(tail), sum(len(p) for p in prompts) * 0.8)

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
                # Start the thread on its historical base; resume after the upgrade.
                base = ROOM_BASE_515CE88 if turn == 0 else BASE_INSTRUCTIONS
                with patch("lantern.codex_session.BASE_INSTRUCTIONS", base), OpenRouterGateway(
                        "fixture", route="fastest", tools=[tool], reserve=reserve, settle=lambda *_: None,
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
            self.assertEqual(req["input"][0]["content"][0]["text"], BASE_INSTRUCTIONS)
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
        self._exercise_restore(5500)

    def test_restore_when_the_rolling_wire_was_short_but_original_history_is_long(self):
        self._exercise_restore(100, " ".join(f"reading-{i:05}" for i in range(6000)))

    def test_parallel_rolling_speaker_drives_native_compaction_from_the_control_receipt(self):
        persona = "Synthetic trial persona."
        tool = {"name": "chess_analyze", "description": "Chess", "inputSchema": {"type": "object"}}
        original, summary = "The reading is MARBLE-71.", "Control checkpoint; readings filed."
        speaker, control = [TrialIdentity("period", p) for p in ("max_fit", "compaction")]
        attempts, snapshots = [], []

        @contextmanager
        def provider(body, _headers):
            request = json.loads(body)
            attempts.append(request)
            text = original if len(attempts) == 1 else "Ordinary reply." if request["tools"] else summary
            item = {"type": "message", "role": "assistant", "id": f"msg_{len(attempts)}", "status": "completed",
                    "content": [{"type": "output_text", "text": text}]}
            yield reply(len(attempts), item, input_tokens=100)

        def capture(**sample):
            snapshots.append(sample["compaction_wire"])
            return lambda: {"input_tokens": 5500, "output_tokens": 10, "total_tokens": 5510}

        with TemporaryDirectory() as tmp:
            home, work = Path(tmp) / "home", Path(tmp) / "work"
            home.mkdir()
            work.mkdir()
            (home / "config.toml").write_text("model_auto_compact_token_limit = 4200\n", encoding="utf-8")
            tid = None
            for prompt in ("Take the reading.", "Recall the reading."):
                bound = NativeTrialHistory(home, persona)
                rolling = RollingArm(history_source=bound, mode="max_fit", window_tokens=110000)
                hooks = {"identity": control, "reserve": lambda *_: 2, "observe": lambda *_: None,
                         "settle": lambda *_: None, "finish": None}
                with OpenRouterGateway("fixture", route="fastest", tools=[tool], reserve=lambda *_, **_kw: 1,
                        settle=lambda *_: None, observe=lambda *_: None, unregistered=lambda *_: None,
                        trial_rolling=rolling, long_native_history=True, trial_identity=speaker,
                        trial_compaction_hooks=hooks, on_trial_admitted=capture, open_upstream=provider,
                        resuming=tid is not None) as gate:
                    result = asyncio.run(run_turn(
                        codex_bin=os.environ.get("LANTERN_CODEX_BIN") or shutil.which("codex"),
                        codex_home=home, workspace=work, model=MODEL, provider="lantern", persona=persona,
                        prompt=prompt, tools=[tool], dispatch=lambda *_: {}, thread_id=tid,
                        base_url=gate.base_url, env={"LANTERN_GATEWAY_TOKEN": gate.token}, timeout=28,
                        on_turn_started=bound.on_turn_started))
                tid = result.thread_id
        self.assertEqual([r["instructions"].splitlines()[0] for r in attempts],
                         [speaker.marker, control.marker, speaker.marker])
        self.assertEqual([bool(r["tools"]) for r in attempts], [True, False, True])
        self.assertIn(original, json.dumps(attempts[-1]["input"]))
        self.assertNotIn(summary, json.dumps(attempts[-1]["input"]))
        self.assertIn(summary, json.dumps(snapshots[-1]["input"]))
        self.assertTrue(all(r["instructions"].startswith(control.marker) for r in snapshots))

    def _exercise_restore(self, rolling_usage, first_report=""):
        tool = {"name": "chess_analyze", "description": "Chess", "inputSchema": {"type": "object"}}
        prompts = ["Record the measurement.", "Recall the measurement.", "Continue after the switch."]
        marker = "The original reading was MICA-27."
        summary = "Checkpoint from the synthetic provider."
        pressure = 5500
        requests, lifecycle, windows = [], [], [[], [], []]

        @contextmanager
        def provider(body, headers):
            request = json.loads(body)
            requests.append(request)
            serial = len(requests)
            ordinary = bool(request["tools"])
            text = marker + first_report if serial == 1 else ("Acknowledged." if ordinary else summary)
            item = {"type": "message", "role": "assistant", "id": f"msg_{serial}", "status": "completed",
                    "content": [{"type": "output_text", "text": text}]}
            tokens = pressure if serial == 1 else rolling_usage if serial == 2 else 100
            yield reply(serial, item, input_tokens=tokens)

        with TemporaryDirectory() as tmp:
            state = Path(tmp).resolve()
            home, work = state / "codex", state / "work"
            home.mkdir()
            work.mkdir()
            tid = None
            (home / "config.toml").write_text("model_context_window = 16000\nmodel_auto_compact_token_limit = 4200\n",
                                              encoding="utf-8")
            for turn in range(3):
                bound = NativeTrialHistory(home, "Test.")
                arm = RollingArm(history_source=bound, mode="batched", window_tokens=110000, batch_size=4) if turn == 1 else None
                restore = turn == 2 and needs_native_restore(home, tid, byte_threshold=65000)
                if turn == 2:
                    self.assertEqual(restore, rolling_usage == 100)
                if restore:
                    self.enterContext(patch("lantern.transport.MAX_REQUEST_BYTES", 64000))
                with OpenRouterGateway("fixture", route="fastest", tools=[tool], reserve=lambda *_, **_kw: 1,
                        settle=lambda *_: None, observe=lambda *_: None, unregistered=lambda *_: None,
                        trial_rolling=arm, long_native_history=turn > 0, resuming=tid is not None, open_upstream=provider) as gate:
                    result = asyncio.run(run_turn(
                        codex_bin=os.environ.get("LANTERN_CODEX_BIN") or shutil.which("codex"),
                        codex_home=home, workspace=work, model=MODEL, provider="lantern", persona="Test.",
                        prompt=prompts[turn], tools=[tool], dispatch=lambda *_: {}, thread_id=tid,
                        base_url=gate.base_url, env={"LANTERN_GATEWAY_TOKEN": gate.token}, timeout=28,
                        rolling_input=bool(arm), restore_native=restore, on_turn_started=bound.on_turn_started,
                        on_context_window=lambda _thread, n: windows[turn].append(n),
                        on_compaction=lambda _thread, _item, phase, _at: lifecycle.append(phase)))
                    gate.assert_turn_complete()
                    if restore:
                        self.assertTrue(any(e.get("retry_native_compaction") for e in gate.evidence))
                if tid:
                    self.assertEqual(result.thread_id, tid)
                tid = result.thread_id
                if turn < 2:
                    self.assertEqual([bool(r["tools"]) for r in requests], [True] * (turn + 1))
                    self.assertEqual(lifecycle, [])
            if rolling_usage > 100:
                self.assertIn(marker, json.dumps(requests[1]["input"]))
            checkpoints = requests[2:-1]
            self.assertTrue(checkpoints)
            self.assertTrue(all(not req["tools"] for req in checkpoints))
            self.assertTrue(requests[-1]["tools"])
            self.assertEqual(lifecycle, ["started", "completed"] * len(checkpoints))
            self.assertIn(summary, json.dumps(requests[-1]["input"]))
            if rolling_usage == 100:
                self.assertLess(len(json.dumps(requests[-1])), 64000)
            self.assertTrue(all(windows), windows)
            self.assertEqual(windows[0][-1], windows[2][-1], windows)
            self.assertGreater(windows[1][-1], windows[0][-1], windows)
