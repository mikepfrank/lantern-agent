from contextlib import closing, redirect_stdout
from datetime import datetime, timedelta, timezone
from io import StringIO
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from deploy import worker_restart_guard as guard
from lantern.chat_store import ChatStore


class WorkerRestartGuardTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(TemporaryDirectory())
        self.path = Path(directory) / "chat.sqlite"
        self.db = sqlite3.connect(self.path, timeout=0)
        self.addCleanup(self.db.close)
        self.db.executescript("""
            CREATE TABLE batches(id INTEGER PRIMARY KEY, status TEXT);
            INSERT INTO batches VALUES(7, 'complete');
            CREATE TABLE inbox(batch_id INTEGER);
            CREATE TABLE scheduler(id INTEGER PRIMARY KEY, budget_until TEXT);
        """)
        self.worker = guard.Worker(123, "boot-a", "6789", 2, True)

    def receipt(self):
        self.db.execute("CREATE TABLE worker_restart_ready(pid INTEGER, boot_id TEXT, start_ticks TEXT, batch_id INTEGER)")
        self.db.execute("INSERT INTO worker_restart_ready VALUES (123,'boot-a',6789,7)")
        self.db.commit()

    def test_idle_pool_requires_current_worker_and_latest_batch(self):
        self.assertFalse(guard.may_stop(self.db, True, self.worker))
        self.assertTrue(guard.may_stop(self.db, True, self.worker._replace(tasks=1)))
        self.receipt()
        self.assertTrue(guard.may_stop(self.db, True, self.worker))
        for changes in ({"pid": 125}, {"boot_id": "boot-b"}, {"start_ticks": "6790"}, {"tasks": 0},
                        {"only_main_process": False}, {"tasks": 1, "only_main_process": False}):
            with self.subTest(changes=changes):
                self.assertFalse(guard.may_stop(self.db, True, self.worker._replace(**changes)))
        self.db.execute("INSERT INTO batches VALUES(8, 'complete')")
        self.assertFalse(guard.may_stop(self.db, True, self.worker))

    def test_receipt_written_by_real_store_matches_installer(self):
        store = ChatStore(self.path.parent / "room")
        self.assertTrue(store.record_restart_ready(self.worker[:3]))
        with closing(sqlite3.connect(store.path)) as db:
            self.assertTrue(guard.may_stop(db, True, self.worker))

    def test_linux_snapshot_reads_process_generation_and_rejects_child(self):
        root = self.path.parent
        group = root / "cgroup/system.slice/worker"
        group.mkdir(parents=True)
        boot = root / "proc/sys/kernel/random/boot_id"
        boot.parent.mkdir(parents=True)
        boot.write_text("boot-a\n")
        stat = root / "proc/123/stat"
        stat.parent.mkdir()
        stat.write_text("123 (worker ) name) S " + "0 " * 18 + "6789\n")
        props = "ControlGroup=/system.slice/worker\nTasksCurrent=2\nMainPID=123\n"
        with patch.object(guard.subprocess, "check_output", return_value=props) as show:
            processes = group / "cgroup.procs"
            processes.write_text("123\n")
            def snapshot():
                return guard.worker_snapshot("worker", root / "proc", root / "cgroup")

            self.assertEqual(self.worker, snapshot())
            processes.write_text("123\n555\n")
            self.assertFalse(snapshot().only_main_process)
            processes.write_text("123\n")
            (group / "subgroup").mkdir()
            self.assertFalse(snapshot().only_main_process)
            show.return_value = props.replace("TasksCurrent=2", "TasksCurrent=[not set]")
            with self.assertRaises(ValueError):
                snapshot()

    def test_active_turn_and_queued_input_still_block(self):
        self.receipt()
        self.db.execute("UPDATE batches SET status='active'")
        self.assertFalse(guard.may_stop(self.db, True, self.worker))
        self.db.execute("UPDATE batches SET status='complete'")
        self.db.execute("INSERT INTO inbox VALUES(NULL)")
        self.assertFalse(guard.may_stop(self.db, True, self.worker))
        now = datetime.now(timezone.utc)
        self.db.execute("INSERT INTO scheduler VALUES(1,?)", ((now + timedelta(hours=1)).isoformat(),))
        self.assertTrue(guard.may_stop(self.db, True, self.worker))
        self.assertFalse(guard.may_stop(self.db, False, self.worker))
        self.db.execute("UPDATE scheduler SET budget_until=?", ((now - timedelta(hours=1)).isoformat(),))
        self.assertFalse(guard.may_stop(self.db, True, self.worker))

    def test_guard_locks_admission_and_rejects_changed_service(self):
        self.receipt()
        def verify_locked():
            with self.assertRaisesRegex(sqlite3.OperationalError, "locked"):
                self.db.execute("BEGIN IMMEDIATE")
            return "\n"

        for after, expected in ((self.worker, "123"), (self.worker._replace(pid=789), "busy")):
            with self.subTest(after=after), \
                    patch.object(guard, "worker_snapshot", side_effect=[self.worker, after]), \
                    patch("sys.stdin") as pipe, redirect_stdout(StringIO()) as output:
                pipe.readline.side_effect = verify_locked
                guard.hold_guard(self.path, True, "lantern-chat.service")
                self.assertEqual(output.getvalue().strip(), expected)
                self.assertEqual(pipe.readline.call_count, int(expected == "123"))
                self.db.execute("BEGIN IMMEDIATE")
                self.db.rollback()
