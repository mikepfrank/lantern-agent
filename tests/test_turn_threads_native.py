"""Opt-in native Codex migration and restart. All model calls stay local."""

import asyncio
from contextlib import closing, contextmanager, redirect_stderr
from io import StringIO
import json
import os
from pathlib import Path
import shutil
import sqlite3
from tempfile import TemporaryDirectory
from threading import Thread
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from lantern.__main__ import main
from lantern.chat_worker import process_batch
from lantern.transport import _prepare
from test_codex_smoke import reply


def outputs(items):
    for item in items:
        if item.get("type") == "function_call_output":
            value = item["output"]
            if isinstance(value, list):
                value = value[0]["text"]
            yield item["call_id"], json.loads(value)


@unittest.skipUnless(os.environ.get("LANTERN_TEST_CODEX") == "1", "opt in with LANTERN_TEST_CODEX=1")
class NativeTurnThreads(unittest.TestCase):
    def test_room_history_survives_fresh_threads_policy_change_and_restart(self):
        binary = os.environ.get("LANTERN_CODEX_BIN") or shutil.which("codex")
        self.assertTrue(binary, "Cannot find native Codex")
        state = Path(self.enterContext(TemporaryDirectory(prefix="lantern-turn-threads-"))).resolve()
        args = SimpleNamespace(command="worker", state=state, codex=binary, persona=None, route="fastest",
                               private_lightsail_cli=True, heritage_dir=None, heartbeat_minutes=60)
        log = self.enterContext(redirect_stderr(StringIO()))
        self.enterContext(patch.dict(os.environ, OPENROUTER_API_KEY="offline", OPENAI_API_KEY="offline",
                                     ANTHROPIC_API_KEY="offline", LANTERN_TURN_THREADS="1"))
        self.enterContext(patch("lantern.luna.Luna.screen",
                                return_value={"escalate": False, "summary": "Local fixture.", "evidence": ""}))
        self.enterContext(patch("lantern.review_vendors.request_json", side_effect=AssertionError("Unexpected vendor call")))
        native, upstream, rooms, batches, settlements = [], [], [], [], []
        progress = "Logged the chart sample."
        prompts = ("Read ALPHA-71.", "Log BRAVO-23.", "Remember CHARLIE-94.", "Verify DELTA-18.")
        answers = ("Legacy reading saved.", "New reading recorded.", "Batch retained.", "Receipt checked.")

        def capture(native_request, *args, **kwargs):
            # Capture the local request before the rolling selector restores prior turns.
            native.append(json.dumps(native_request["input"]))
            return _prepare(native_request, *args, **kwargs)

        @contextmanager
        def provider(body, headers):
            upstream.append(json.loads(body)["input"])
            serial = len(upstream)
            if serial in (2, 5):
                name, call_id, params = (
                    ("message_operator", "call_progress", {"text": progress}) if serial == 2 else
                    ("history_open", "call_lookup", {"ref": "result:call_progress", "before": 0, "after": 0}))
                params["rationale"] = "Record and verify the requested observation."
                item = {"type": "function_call", "id": f"fc_{serial}", "status": "completed",
                        "call_id": call_id, "name": name, "arguments": json.dumps(params)}
            else:
                item = {"type": "message", "id": f"msg_{serial}", "status": "completed", "role": "assistant",
                        "content": [{"type": "output_text", "text": answers[len(batches) - 1]}]}
            yield reply(serial, item, provider="Test provider")

        def settlement(*args, **kwargs):
            thread = Thread(*args, **kwargs)
            settlements.append(thread)
            return thread

        def boot(indices):
            async def room(_, chat, turn, route, **options):
                chat.recover()
                options["on_start"]()
                for i in indices:
                    if i in (1, 2):
                        chat.submit("/context max-fit" if i == 1 else "/context batched")
                    chat.submit(prompts[i])
                    batch = chat.claim(include_scheduled=False)
                    batches.append(batch.id)
                    if i:
                        self.assertEqual(batch.context_trial.mode, "max_fit" if i == 1 else "batched")
                    await process_batch(chat, batch, turn, route)
                    self.assertEqual(chat.events()[-1].text, answers[i], log.getvalue()[-3000:])
                    rooms.append(chat.status()["thread_id"])
                if len(batches) == len(prompts):
                    self.assertEqual([e.text for e in chat.events() if e.role == "lantern"],
                                     [answers[0], progress, *answers[1:]])

            with patch("lantern.__main__.serve", room):
                try:
                    asyncio.run(asyncio.wait_for(main(args), timeout=90))
                finally:
                    for thread in settlements:
                        thread.join(timeout=10)
                        self.assertFalse(thread.is_alive())
                    settlements.clear()

        with patch("lantern.transport._prepare", capture), patch("lantern.transport._open_upstream", provider), \
                patch("lantern.__main__.Thread", settlement):
            boot([0, 1, 2])  # Establish the original room, then switch between pinned policies.
            boot([3])  # The persisted batched policy and history must survive a cold start.

        root = rooms[0]
        self.assertTrue(root)
        self.assertEqual(rooms, [root] * 4)
        with closing(sqlite3.connect(state / "chat.sqlite")) as db:
            rows = db.execute("""SELECT batch_id,room_thread,native_thread,native_turn
                                 FROM room_native_turns ORDER BY batch_id""").fetchall()
        self.assertEqual([(r[0], r[1]) for r in rows], [(b, root) for b in batches[1:]])
        self.assertTrue(all(r[2] and r[3] for r in rows))
        self.assertEqual(len({root, *(r[2] for r in rows)}), 4)
        self.assertEqual(len({r[3] for r in rows}), 3)
        sequence = (0, 1, 1, 2, 3, 3)
        with closing(sqlite3.connect(state / "usage.sqlite")) as db:
            charges = db.execute("SELECT thread,batch_id FROM request_details ORDER BY rowid").fetchall()
        self.assertEqual(charges, [(root, batches[i]) for i in sequence])

        self.assertEqual((len(native), len(upstream)), (6, 6))
        for i, local, items in zip(sequence, native, upstream):
            self.assertIn(prompts[i], local)
            visible = json.dumps(items)
            for previous in (*prompts[:i], *answers[:i]):
                self.assertNotIn(previous, local)
                self.assertEqual(visible.count(previous), 1, previous)
            self.assertEqual(visible.count(prompts[i]), 1)
            self.assertLessEqual(visible.count("<environment_context>"), 1)
        receipt, = outputs(upstream[2])
        self.assertEqual(receipt[0], "call_progress")
        self.assertEqual(receipt[1]["delivered_to"], "operator chat")
        for items in upstream[3:5]:
            self.assertEqual(list(outputs(items)), [receipt])
        replay, lookup = outputs(upstream[5])
        self.assertEqual(replay, receipt)
        self.assertEqual(lookup[0], "call_lookup")
        opened = lookup[1]["item"]
        self.assertEqual((opened["ref"], opened["tool"], opened["turn"]),
                         ("result:call_progress", "message_operator", batches[1]))
        self.assertIn(f"room:{receipt[1]['event_id']}", opened["related"])
