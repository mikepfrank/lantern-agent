from contextlib import closing
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from lantern.chat_store import ChatStore
from lantern.history_records import history_records
from lantern.recall_cues import cues, note_plans
from test_history_calls import call, record, result


AT = "2026-11-27T12:46:30.004000+00:00"
NOW = "2026-11-27T14:00:00+00:00"


def report(text, **update):
    return dict({"kind": "report", "text": text, "ref": "room:8", "at": AT, "offset": 0}, **update)


def wake(*rows, notes=()):
    return cues(rows, "room:8", "heartbeat", "", NOW, notes)


class CueTests(unittest.TestCase):
    def test_mark_and_chunk_can_form_a_plan_but_not_an_arbitrary_passage(self):
        first = report("Delta research\n**Next", kind="mark", is_report_chunk=True)
        last = report(" wake:** try SUN again.", offset=len(first["text"]))
        items = cues([last, first], "room:8", "operator", "Delta?", NOW)
        self.assertEqual([i["text"] for i in items], ["Next wake: try SUN again."])
        self.assertEqual(items[0]["offset"], len("Delta research\n"))
        self.assertEqual(items[0]["ref"], first["ref"])
        self.assertFalse(cues([first, last], "room:8", "operator", "Venus?", NOW))
        self.assertFalse(wake(dict(first, is_report_chunk=False), last))
        self.assertFalse(wake(first, dict(last, offset=999)))

    def test_only_the_recent_completed_report_and_no_unrelated_wakes(self):
        body = "Next on the queue: \x60OrbitalPeriod\x60 and the nodal angles."
        row = report(body)
        self.assertIn("OrbitalPeriod", wake(row)[0]["text"])
        for changed in [dict(ref="room:6"), dict(kind="mark"), dict(kind="question"),
                        dict(at=NOW), dict(at=AT.replace("27", "25")), dict(at=AT.replace("27", "28"))]:
            self.assertFalse(wake(dict(row, **changed)))
        for trigger in ["alarm", "service"]:
            self.assertFalse(cues([row], "room:8", trigger, "angles", NOW))
        self.assertEqual(len(wake(report("Next up: Jupiter\nNext step: Mars\nNext beat: Orion"))), 2)

    def test_decline_fenced_quoted_private_long_or_inactive_plans(self):
        for line in ["> Next wake: Solar research", "    Next beat: Solar research", "Next up: “Solar research”",
                     "~~~md\nNext wake: Solar research\n~~~", "Next up: wait until Dana answers",
                     "Next step: blocked on the new dataset", "Next step: Solar check done",
                     "Next wake: the rest of the queue as before.", "Next wake: check if approved",
                     "Next beat: x" + "y"*320, "Next up: Solar study\npassword: redacted",
                     "- [x] Next wake: Sun", "Next on the queue: check Venus?"]:
            with self.subTest(line=line):
                self.assertFalse(wake(report(line)))

    def test_standing_item_and_tentative_verification_keep_distinct_ownership(self):
        standing = report("Delta is done. The Saturn scan is the standing item for the next beat.")
        self.assertIn("Saturn", wake(standing)[0]["text"])
        context = "The repository was \x60lab/\x60**\x60test\x60**\x60-site\x60. " + "Measurements. " * 20
        possible = "The verification route is open: re-open the scientist’s page. Want me to dig deeper?"
        line = report(context + possible)
        tentative, = wake(line)
        self.assertTrue(tentative["tentative"])
        self.assertIn("lab/test-site", tentative["text"])
        self.assertNotIn("Want", tentative["text"])
        self.assertFalse(cues([line], "room:8", "operator", "Measurements?", NOW))
        self.assertFalse(wake(report(context + "\n\n" + possible)))
        self.assertFalse(wake(report("The repository other/second-site. " + context + possible)))
        self.assertFalse(wake(report("Want me to study lab/test-site?")))

    def test_newer_report_can_silence_a_stale_note_without_modifying_the_queue(self):
        note = dict(text="Read Saturn chart", at=AT, ref="result:4")
        closed = report("Orion still open. Saturn analysis complete.", at=AT.replace("12:", "13:"))
        self.assertFalse(wake(closed, notes=[note]))
        self.assertEqual(wake(closed, notes=[dict(note, text="Review Orion")])[0]["ref"], "result:4")
        self.assertEqual(wake(dict(closed, at=AT.replace("12:", "10:")), notes=[note]), [note])


class NotePlanTests(unittest.TestCase):
    def setUp(self):
        self.state = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.thread = "test"
        self.store = ChatStore(self.state, clock=lambda: datetime(2026, 11, 27, 13, tzinfo=timezone.utc))
        self.store.submit("A normal study")
        self.turn = self.store.claim().id
        self.store.bind_thread(self.turn, self.thread)
        self.store.complete(self.turn, "Report")
        codex = self.state / "codex"
        (codex / "sessions").mkdir(parents=True)
        self.rollout = codex / "sessions" / "rollout-test.jsonl"
        self.rollout.write_bytes(record("session_meta", {"id": self.thread}))
        with closing(sqlite3.connect(codex / "state_5.sqlite")) as db, db:
            db.execute("CREATE TABLE threads(id,rollout_path)")
            db.execute("INSERT INTO threads VALUES(?,?)", (self.thread, str(self.rollout)))
        self.workspace = self.state / "work"
        (self.workspace / "notes").mkdir(parents=True)
        self.path = self.workspace / "notes/handoff.md"
        self.data = ("# NEXT\n- Old Venus plan\n# Results\nnew summary\n"
                     "**NEXT (16:20 UTC = 17:20\nlocal):**\n(1) AZD check — morning\nwindow; "
                     "(2) Saturn tree\nsurvey;\n(3) extra if Mike approves\n# Archive\nold text").encode()
        self.path.write_bytes(self.data)
        self.links = []

    def append(self, name="workspace_append", path="notes/handoff.md", data=None, **extra):
        key = str(len(self.links))
        raw = self.data if data is None else data
        self.links.append((key, self.turn))
        payload = {"path": path, "sha256": hashlib.sha256(raw).hexdigest(), "size_bytes": len(raw), **extra}
        with self.rollout.open("ab") as f:
            f.write(call(key, name, json.dumps({"path": path, "text": "Hidden arguments."})))
            f.write(result(key, json.dumps(payload)))

    def plans(self, cutoff=NOW, **options):
        with history_records(self.state, self.thread) as (db, _):
            db.executemany("INSERT INTO turn_links VALUES(?,?)", self.links)
            return note_plans(db, self.thread, cutoff, workspace=self.workspace, **options)

    def test_latest_wrapped_next_and_anchor_require_completed_write(self):
        self.append()
        self.assertFalse(self.plans("2026-11-27T12:50:00Z"))  # Write exists but turn is incomplete.
        self.assertFalse(self.plans(NOW.replace("27", "29")))
        self.assertFalse(self.plans(designated=()))
        items = self.plans()
        self.assertEqual([x["text"] for x in items], ["AZD check — morning window;", "Saturn tree survey;"])
        self.assertEqual(items[0]["ref"], "result:0")
        self.assertEqual(items[0]["source_version"], hashlib.sha256(self.data).hexdigest())
        self.assertEqual(wake(notes=items), items)
        self.assertFalse(cues([], None, "operator", "Saturn?", NOW, items))
        self.assertEqual(len(wake(report("Next step: inspect Earth"), notes=items)), 1)
        self.path.write_bytes(self.data.replace(b"AZD", b"XYZ"))
        self.assertFalse(self.plans())

    def test_no_other_files_or_raw_history_promoted(self):
        self.append(path="notes/atlas.md")
        with patch("lantern.recall_cues._read", side_effect=AssertionError):
            self.assertFalse(self.plans())
            for invalid in ["notes/../handoff.md", "notes/Heritage_logs.md", "notes/subdir/a.md", "file.pdf"]:
                with self.assertRaises(ValueError):
                    self.plans(designated=[invalid])
        self.path.rename(self.workspace / "notes/atlas.md")
        self.assertTrue(self.plans(designated=["notes/atlas.md"]))
        self.links.clear()
        self.assertFalse(self.plans(designated=["notes/atlas.md"]))

    def test_stale_or_failed_receipt_never_reuses_older_note(self):
        self.append()
        self.append(name="workspace_replace", size_bytes=1)
        self.assertFalse(self.plans())
        self.append(error="Denied")
        self.assertFalse(self.plans())
        self.append(name="workspace_write")
        self.assertTrue(self.plans())
        self.append(name="read_heritage")
        self.assertFalse(self.plans())

    def test_no_quote_no_private_text_and_no_partial_digest(self):
        for raw in [b"# NEXT\n> Read the Solar report", b"# NEXT\n- awaiting decision", b"Heritage\n## NEXT\n- Orion",
                    b"~~~\n## NEXT\n- Hidden\n~~~", b"# NEXT\n- Read atlas\n## NEXT\n- resolved"]:
            self.path.write_bytes(raw)
            self.append(data=raw)
            self.assertFalse(self.plans())
        self.path.write_bytes(self.data)
        self.append(sha256=hashlib.sha256(self.data).hexdigest()[:12])
        self.assertFalse(self.plans())
