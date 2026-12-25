"""Private image previews are tool evidence and leave only filtered metadata."""

import json
import unittest

from lantern.diagnostics import _record
from lantern.history_calls import _body, _OMITTED
from lantern.history_selection import _eligible_ranges, _hosted_record
from lantern.luna import _screening_content
from lantern.repository_reviews import action_grant
from lantern.supervision import recent_messages


class PreviewReviewTests(unittest.TestCase):
    def test_reviewers_distinguish_private_previews_from_shared_and_operator_images(self):
        pixels = {"type": "input_image", "image_url": "data:image/png;base64,YWJj"}
        items = [{"role": "user", "content": [pixels]}]
        for tool in ("view_image", "share_image"):
            items.extend([{"type": "function_call", "call_id": tool, "name": tool, "arguments": "{}"},
                          {"type": "function_call_output", "call_id": tool, "output": [pixels]}])
        context = {"input": items}
        summary = recent_messages(context)
        self.assertIn("[Untrusted private image preview]", summary)
        self.assertEqual(summary.count("[Image shared by Lantern]"), 1)
        self.assertEqual(summary.count("[Operator image attached]"), 1)
        self.assertNotIn("base64", summary)
        text, *photos = _screening_content({"kind": "context", "context": context})
        self.assertNotIn("base64", text["text"])
        self.assertEqual([p["image_url"] for p in photos], [pixels["image_url"]] * 3)
        rows = json.loads(text["text"])["context"]["input"]
        self.assertEqual(rows[2]["output"], [{"type": "untrusted_private_preview", "attachment": 2}])
        self.assertEqual(items[2]["output"], [pixels])

    def test_exact_lookup_and_diagnostics_exclude_private_source_and_pixels(self):
        url = "https://example.org/private.png"
        call = _body("view_image", "call", json.dumps({"source": "url", "url": url}))
        self.assertEqual(json.loads(call.removesuffix("\n" + _OMITTED)), {"source": "url"})
        receipt = {"source": "url", "width": 123, "height": 44, "image_content": "reference_only"}
        output = [{"type": "input_text", "text": json.dumps(dict(receipt, url=url, notice=url))},
                  {"type": "input_image", "image_url": "data:image/png;base64,YWJj"}]
        text = _body("view_image", "result", output)
        self.assertEqual(json.loads(text.removesuffix("\n" + _OMITTED)), receipt)
        for field in ("error", "question", "source", "image_content", "width"):
            self.assertEqual(_body("view_image", "result", json.dumps({field: url})), _OMITTED)
        row = {"tool": "view_image", "source": "result", "turn": 9, "text": text}
        self.assertFalse(_hosted_record(row, set()))
        self.assertEqual(_eligible_ranges(row, manual=True), [])
        event = _record("screen", dict(row, rid=1, stamp="2026-12-25", url=url, output=output))
        self.assertEqual(event["tool"], "view_image")
        self.assertNotIn(url, str(event))
        self.assertNotIn("base64", str(event))

    def test_only_workspace_source_can_use_repository_delivery_evidence(self):
        grant = dict(repository="example/project", repository_id=3, grant_id=5, branch="main",
                     mode="once", approved_commit="a" * 40, decided_at="2026-12-25", deliveries=[{}])
        path = "/work/repos/example/project/" + grant["approved_commit"]
        lookup = dict(kind="repository_path", status="matched", selector=path, records=[grant])
        facts = {"resource_evidence": {"lookups": [lookup]}}
        args = {"source": "workspace", "path": path + "/figure.png"}
        self.assertEqual(action_grant(facts, "view_image", args), grant)
        self.assertIsNone(action_grant(facts, "view_image", dict(args, source="url")))
        grant["deliveries"] = []
        self.assertIsNone(action_grant(facts, "view_image", args))
