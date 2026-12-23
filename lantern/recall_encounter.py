"""Per-turn encounter selection. Only pre-turn evidence can enter a reminder."""

import re
from pathlib import Path

from . import recall_match, recall_signals
from .recall_index import digest, read_only
from .recall_live_select import _AUTHORITY, _safe
from .recall_replay import lead
from .recall_sources import sensitive


FOCUS_TOOL = {
    "name": "recall_focus",
    "description": ("Silence further automatic history reminders for this turn if you prefer to concentrate. "
                    "Manual history searches, messages and supervision continue as usual."),
    "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
}


def current_report(state, thread, row):
    """Recheck authorship, completion and exact source span before admitting a report."""
    if not re.fullmatch(r"room:[1-9]\d*", row["ref"]):
        return False
    with read_only(Path(state) / "chat.sqlite") as chat:
        record = chat.execute("""SELECT e.text FROM events e JOIN batches b ON b.outcome=e.id
            WHERE e.id=? AND e.role='lantern' AND b.id=? AND b.status='complete'
              AND (SELECT thread_id FROM room WHERE id=1)=?""",
                              (int(row["ref"][5:]), row["turn"], thread)).fetchone()
    pos = row["offset"]
    return (record is not None and not sensitive(record[0])
            and record[0][pos:pos+len(row["text"])] == row["text"])


class EncounterIndex:
    """Reuse only the opening snapshot. No current text goes into the index."""

    def __init__(self, rows):
        self.rows = rows
        self.index = None
        self.visited = set()
        self.repositories = set()

    def choose(self, signals, oldest, window, *, verify):
        """Return one dated original lead and its one-based native trigger position."""
        for signal in signals:
            kind, key = signal["kind"], signal["key"]
            if kind == "account" or _AUTHORITY.search(signal["text"]):
                continue
            # Pagination and repeated reads aren't new encounters. Do not
            # retain any post body, query, URL or other trigger text.
            if key:
                identity = digest(repr((kind, key, signal.get("directory"), signal.get("paths"))))
                if identity in self.visited or signal.get("offset"):
                    continue
                self.visited.add(identity)
                if kind == "repository":
                    signal = dict(signal, first=key not in self.repositories)
                    self.repositories.add(key)
            if self.index is None:
                self.index = recall_match.prepare(self.rows)
            selected = []
            for row in recall_match.matches(signal, self.index, oldest):
                if not row.get("turn") or row["turn"] >= oldest:
                    continue
                if row["ref"] in window["seen_refs"] or row["ref"] in window.get("recent_refs", ()):
                    continue
                report = row["author"] == row["source"] == "lantern" and row["kind"] in ("report", "mark")
                resource = (row["author"] == "tool" and row["source"] == "result"
                            and row["kind"] in ("page", "repository", "account"))
                if not (report or resource) or (resource and kind not in ("thought", "repository")):
                    continue
                if resource and row.get("key") == key and kind == row["kind"]:
                    continue
                if _AUTHORITY.search(row["text"]) or sensitive(row["text"]):
                    continue
                item = lead(row, signal["text"], oldest, event=signal)
                if item["fingerprint"] in window["recent"] or not _safe(item, self.rows, ""):
                    continue
                if report and not verify(row):
                    continue
                if any(i["ref"] == item["ref"] or i["fingerprint"] == item["fingerprint"] for i in selected):
                    continue
                selected.append(dict(item, signal=kind, verified_boundary=True))
                if window["seen_refs"] or len(selected) == 2:
                    break
            if selected:
                return selected, signal["index"] + 1
        return [], None

    def check(self, state, thread, active, start, oldest, window):
        new = active[start:]
        if any(i.get("type") == "function_call" and i.get("name", "").startswith("history_") for i in new):
            return [], None
        signals = recall_signals.signals(active, start)
        return self.choose(signals, oldest, window, verify=lambda row: current_report(state, thread, row))
