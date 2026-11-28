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
from lantern.transport import MODEL, OpenRouterGateway
from test_codex_smoke import reply


@unittest.skipUnless(os.environ.get("LANTERN_TEST_CODEX") == "1", "requires native Codex")
class RollingNativeTests(unittest.TestCase):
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
