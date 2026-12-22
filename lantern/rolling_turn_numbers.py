"""Resolve native history turns to verified room turn numbers once per rolling room turn."""

from contextlib import nullcontext
import sqlite3

from .history_records import history_records


def room_turn_numbers(state, room_usage, thread, *, history=None):
    if not thread:
        return {}
    try:
        snapshot = nullcontext((history, ())) if history is not None else history_records(state, thread)
        with snapshot as (db, _):
            sources = []
            parameters = ()
            if db.execute("SELECT 1 FROM sqlite_temp_master WHERE name='native_turn_links'").fetchone():
                # Exact joins from original call or delivered message IDs, including pre-trial turns.
                sources.append("SELECT native_turn,turn FROM native_turn_links")
            if room_usage.is_file():
                db.execute("ATTACH DATABASE ? AS usage", (room_usage.resolve().as_uri() + "?mode=ro",))
                if any(row["name"] == "newest_ref" for row in db.execute("PRAGMA usage.table_info(request_context)")):
                    # newest_ref belongs to the turn that made the request, including Service wakes.
                    sources.append("""SELECT substr(c.newest_ref,1,instr(c.newest_ref,'/')-1) AS native_turn,
                                      d.batch_id AS turn FROM usage.request_context c
                                      JOIN usage.request_details d ON d.id=c.request_id
                                      WHERE d.thread=? AND d.batch_id>0 AND c.mode IN ('max_fit','batched')
                                      AND instr(c.newest_ref,'/')>1""")
                    parameters = (thread,)
            if not sources:
                return {}
            sql = "SELECT native_turn,min(turn) FROM (" + " UNION ALL ".join(sources) + """)
                   GROUP BY native_turn HAVING count(DISTINCT turn)=1"""
            return dict(db.execute(sql, parameters))
    except (OSError, sqlite3.Error, ValueError):
        # Older or unavailable evidence must not assign a guessed number or prevent a room turn.
        return {}
