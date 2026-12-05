"""Hold room admission while the installer stops an idle systemd worker."""

from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
import sqlite3
import subprocess
import sys
from typing import NamedTuple


class Worker(NamedTuple):
    pid: int
    boot_id: str
    start_ticks: str
    tasks: int
    only_main_process: bool


def worker_snapshot(unit, proc=Path("/proc"), cgroups=Path("/sys/fs/cgroup")):
    result = subprocess.check_output(
        ["systemctl", "show", unit, "--property=MainPID,TasksCurrent,ControlGroup"],
        text=True, timeout=4,
    )
    props = dict(line.split("=", 1) for line in result.splitlines())
    pid, tasks = int(props["MainPID"]), int(props["TasksCurrent"])
    group = PurePosixPath(props["ControlGroup"])
    if pid < 1 or tasks < 1 or not group.is_absolute() or len(group.parts) < 2 or ".." in group.parts:
        raise ValueError("Invalid service state")
    boot_id = (proc / "sys/kernel/random/boot_id").read_text().strip()
    # Field 22 follows the process name in parentheses, which can contain spaces and ')'.
    start_ticks = (proc / str(pid) / "stat").read_text().rpartition(")")[2].split()[19]
    if not boot_id or not start_ticks.isdecimal():
        raise ValueError("Missing process identity")
    cgroup = cgroups.joinpath(*group.parts[1:])
    processes = (cgroup / "cgroup.procs").read_text().split()
    # Lantern's unit has no delegated subgroups. Unknown topology requires inspection.
    only_main = processes == [str(pid)] and not any(entry.is_dir() for entry in cgroup.iterdir())
    return Worker(pid, boot_id, start_ticks, tasks, only_main)


def may_stop(db, worker_only, worker):
    busy, queued = db.execute("""SELECT EXISTS(SELECT 1 FROM batches WHERE status='active'),
                                 EXISTS(SELECT 1 FROM inbox WHERE batch_id IS NULL)""").fetchone()
    if busy or not worker.only_main_process:
        return False
    if queued:
        # A budget-paused turn cannot start. Its inbox row survives a worker-only restart.
        if not worker_only or not db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='scheduler'").fetchone():
            return False
        row = db.execute("SELECT budget_until FROM scheduler WHERE id=1").fetchone()
        if not row or not row[0] or datetime.fromisoformat(row[0]) <= datetime.now(timezone.utc):
            return False
    if worker.tasks == 1:
        return True
    if worker.tasks < 1 or not db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='worker_restart_ready'").fetchone():
        return False
    latest, = db.execute("SELECT COALESCE(MAX(id), 0) FROM batches").fetchone()
    receipts = db.execute("SELECT pid, boot_id, start_ticks, batch_id FROM worker_restart_ready").fetchall()
    return receipts == [(worker.pid, worker.boot_id, worker.start_ticks, latest)]


def hold_guard(database, worker_only, unit):
    with closing(sqlite3.connect(Path(database).resolve().as_uri() + "?mode=rw", uri=True, timeout=5)) as db:
        db.execute("BEGIN IMMEDIATE")
        worker = worker_snapshot(unit)
        if not may_stop(db, worker_only, worker) or worker_snapshot(unit) != worker:
            print("busy", flush=True)
            return
        print(worker.pid, flush=True)
        sys.stdin.readline()


if __name__ == "__main__":
    hold_guard(sys.argv[1], sys.argv[2] == "true", sys.argv[3])
