"""Poll one already-open silent trial from a separate, time-limited service."""

import argparse
from contextlib import closing
from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import time


def pending(state, first):
    """Leave the encoder and history index alone while the worker has work."""
    with closing(sqlite3.connect((state / "chat.sqlite").as_uri() + "?mode=ro", uri=True, timeout=2)) as db:
        return db.execute("""SELECT EXISTS(SELECT 1 FROM batches WHERE status='complete' AND id>=?)
            AND NOT EXISTS(SELECT 1 FROM batches WHERE status='active')
            AND NOT EXISTS(SELECT 1 FROM inbox WHERE batch_id IS NULL)""", (first,)).fetchone()[0]


def observe(state, archive, trial, once):
    app = [sys.executable, "-I", str(archive), "--state", str(state), "recall"]

    def invoke(*args):
        # Do not put CLI output, exceptions containing source text or private identifiers in the journal.
        run = subprocess.run([*app, *args], capture_output=True, timeout=300, check=True)
        return json.loads(run.stdout)

    first = None
    last = None
    while True:
        try:
            report = invoke("report")
            if report.get("id") != trial:
                print("Trial changed. Exiting.", flush=True)
                return
            if report["status"] == "open":
                if first is None:
                    first = report["first_turn"]
                if pending(state, first):
                    report = invoke("collect", "--limit", "2")
                    if report.get("id") != trial:
                        return
                    if report["added"]:
                        latest = invoke("report", "--trial", str(trial), "--results")
                        first = latest["receipts"][-1]["turn"] + 1
            summary = {k: report[k] for k in ("id", "status", "observed", "candidates", "lexical_fallbacks")}
            if summary != last:
                print(json.dumps(summary), flush=True)
                last = summary
            if once or report["status"] != "open":
                return
            remaining = datetime.fromisoformat(report["until_at"]) - datetime.now(timezone.utc)
            time.sleep(max(1, min(90, remaining.total_seconds())))
        except (sqlite3.Error, subprocess.SubprocessError, ValueError, OSError) as exc:
            print("Observation deferred:", type(exc).__name__, flush=True)
            if once:
                raise SystemExit(1)
            time.sleep(90)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state", type=Path, required=True)
    parser.add_argument("--archive", type=Path, required=True)
    parser.add_argument("--trial", type=int, required=True)
    parser.add_argument("--once", action="store_true")
    args = parser.parse_args()
    observe(args.state.resolve(), args.archive.resolve(), args.trial, args.once)
