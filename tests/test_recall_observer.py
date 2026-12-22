import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

import test_recall_pilot


class ObserverTests(unittest.TestCase):
    def test_disposable_room_waits_for_idle_and_exits_when_full_or_replaced(self):
        room = test_recall_pilot.PilotTests("test_cli_entrypoint")
        self.addCleanup(room.doCleanups)
        room.setUp()
        root = Path(__file__).resolve().parents[1]
        archive = Path(self.enterContext(tempfile.TemporaryDirectory())) / "pilot.pyz"
        subprocess.run([sys.executable, "-I", root / "deploy/pack-release.py", root, archive], check=True)

        def once(trial):
            command = [sys.executable, "-I", root / "deploy/observe-recall.py",
                       "--archive", archive, "--state", room.state, "--trial", str(trial), "--once"]
            env = dict(os.environ, LANTERN_HISTORY_EMBEDDING_SOCKET="", LANTERN_HISTORY_EMBEDDING_MODEL="")
            result = subprocess.run(command, capture_output=True, text=True, env=env, timeout=45, check=True)
            self.assertNotIn("comet", result.stdout)
            self.assertNotIn("room:", result.stdout)
            return result.stdout

        trial = room.command("start", "--turns", "1")["id"]
        room.ask("comet orbital period", "A private answer.")
        room.store.submit("Queued message")
        self.assertEqual(json.loads(once(trial))["observed"], 0)
        active = room.store.claim().id
        self.assertEqual(json.loads(once(trial))["observed"], 0)
        room.store.complete(active, "Active reply")
        self.assertEqual(json.loads(once(trial))["status"], "filled")
        self.assertEqual(json.loads(once(trial))["observed"], 1)
        room.command("start")
        room.ask("Check again?", "Done.")
        self.assertIn("Exiting", once(trial))
        self.assertEqual(room.command("report")["observed"], 0)
