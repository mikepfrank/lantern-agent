"""Compare two private replays without writing to the observer or refreshing history."""

from contextlib import closing
from pathlib import Path
import sqlite3

from . import recall_index as index
from .history_records import history_records
from .recall_boundaries import boundaries
from .recall_cues import note_plans
from .recall_replay import inputs, score, simulate
from .rolling_turn_numbers import room_turn_numbers


def compare(state, thread, args):
    turns = args.turn
    if not 1 <= len(turns) <= 20 or turns != sorted(set(turns)) or turns[0] <= 0:
        raise ValueError("Choose one to 20 distinct positive turn numbers in increasing order.")
    state = Path(state)
    with closing(sqlite3.connect(":memory:")) as scratch:
        scratch.row_factory = sqlite3.Row
        # Vector fills, including any misses from an older replay, stay in RAM.
        with index.read_only(state / "recall" / "pilot-v1.sqlite") as db:
            db.backup(scratch)
        results = []
        model = None
        cooldown = {"baseline": [], "revised": []}
        for turn in turns:
            with history_records(state, thread, snapshot=True) as (history, warnings):
                if results and history.execute("""SELECT 1 FROM chat.batches
                        WHERE status='complete' AND id>? AND id<? LIMIT 1""",
                        (results[-1]["turn"], turn)).fetchone():
                    for pending in cooldown.values():
                        pending.clear()
                numbers = room_turn_numbers(state, state / "usage.sqlite", thread, history=history)
                requests = boundaries(state, thread, turn, numbers=numbers)
                frozen = inputs(history, scratch, thread, turn, requests, warnings, compare=True)
                notes = []
                if frozen["trigger"] == "heartbeat" and args.plan_note:
                    notes = note_plans(history, thread, frozen["cutoff"],
                                       workspace=state / "workspace" / "files", designated=args.plan_note)
            stats, model = score(scratch, thread, frozen, lexical=args.lexical_only, model=model)
            requests = frozen["requests"]
            events = frozen.pop("encounters")
            result = dict(turn=turn, trigger=frozen["trigger"], cutoff=frozen["cutoff"],
                          requests=len(requests), opening_oldest=requests[0]["oldest"] if requests else None,
                          note_cues=len(notes), index=stats, warnings=warnings)
            for policy, pending in cooldown.items():
                revised = policy == "revised"
                attempts = events if revised else [r for r in events if r["kind"] != "post"]
                receipt = simulate(**frozen, encounters=attempts, revised=revised, notes=notes if revised else (),
                                   recent=set().union(*pending[-3:]), focus=args.focus, show_text=args.show_text)
                pending.append({s["fingerprint"] for s in receipt["selected"] if s["verified_boundary"]})
                result[policy] = receipt
            results.append(result)
    return {"comparisons": results, "focus": args.focus}
