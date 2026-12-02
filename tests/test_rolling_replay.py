import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from lantern.rolling_replay import replay_windows


def record(kind, **payload):
    return json.dumps({"type": kind, "payload": payload}) + "\n"


def turn(key, question, answer):
    return (record("event_msg", type="task_started", turn_id=key)
            + record("response_item", type="message", role="user", content=question)
            + record("response_item", type="message", role="assistant", content=answer)
            + record("event_msg", type="task_complete", turn_id=key))


class RollingReplayTests(unittest.TestCase):
    def replay(self, data, **options):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "rollout.jsonl"
            path.write_text(record("session_meta", id="fixture") + data, encoding="utf-8")
            args = dict(window_tokens=180, output_reserve=32, pinned_tokens=8, image_tokens=64,
                        batch_size=2, details=True)
            return replay_windows(path, "fixture", **{**args, **options})

    def test_each_opening_excludes_current_answer_and_checkpoint(self):
        first = turn("t1", "First", "An ordinary answer")
        second = turn("t2", "Next", "Future answer " * 900)
        compacted = record("compacted", replacement_history=[{"role": "user", "content": "CHECKPOINT " * 300}])
        control = self.replay(first + turn("t2", "Next", "Other answer"))
        projection = self.replay(first + compacted + second)
        self.assertEqual(projection, control)
        for mode in ("max_fit", "batched"):
            self.assertEqual(projection["openings"][0][mode]["retained_items"], 1)
            self.assertIsNone(projection["openings"][0][mode]["previously_visible_items_evicted"])
            self.assertEqual(projection["openings"][1][mode]["retained_items"], 3)
        serialized = json.dumps(projection)
        self.assertNotIn("ordinary answer", serialized)
        self.assertNotIn("Future answer", serialized)

    def test_as_of_restart_and_compact_summary_report(self):
        prefix = "".join(turn(f"t{i}", "Question", "Answer") for i in range(12))
        projection = self.replay(prefix + turn("t12", "Next", "Done"))
        self.assertEqual(projection["openings"][:-1], self.replay(prefix)["openings"])
        self.assertGreater(projection["modes"]["max_fit"]["opening_changes"],
                           projection["modes"]["batched"]["opening_changes"])
        summary = self.replay(prefix + turn("t12", "Next", "Done"), details=False)
        self.assertEqual(projection["modes"], summary["modes"])
        self.assertNotIn("openings", summary)

    def test_mandatory_user_input_and_image_allowance_count_toward_the_budget(self):
        image = [{"type": "input_image", "image_url": "private-reference"}]
        with self.assertRaisesRegex(ValueError, "required history"):
            self.replay(turn("t", image, "ok"), image_tokens=180)
        data = (record("event_msg", type="task_started", turn_id="t")
                + record("response_item", type="message", role="user", content="first user input " * 30)
                + record("response_item", type="message", role="user", content="short follow-up")
                + record("event_msg", type="task_complete", turn_id="t"))
        with self.assertRaisesRegex(ValueError, "required history"):
            self.replay(data, window_tokens=95)
