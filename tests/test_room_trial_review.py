from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from lantern import concerns
from lantern.clone_grants import CloneGrants, checkout_path
from lantern.room_trial import RoomPolicyTrial
from lantern.supervision import Supervisor, database


class ComparisonReviewTests(unittest.TestCase):
    def test_hidden_contexts_resolve_grant_after_approval_scrolls_out(self):
        state = Path(self.enterContext(TemporaryDirectory()))
        grants = CloneGrants(state)
        tip = "a" * 40
        checkout = checkout_path("project/science", tip)
        grant = grants._request("project/science", 42, "main", tip, "Study the notes")
        grants.decide(grant["id"], "allow_standing")
        with grants.connect(write=True) as db:
            db.execute("""INSERT INTO deliveries(grant_id,tip,size_bytes,sha256,status,delivered_at)
                VALUES (?,?,10,?,'delivered','2026-11-29T10:00:00Z')""", (grant["id"], tip, "b" * 64))
        supervisor = Supervisor(state, Mock(), Mock(), Mock(), batch_id=417)
        supervisor.bind("room")
        with database(supervisor.path) as db:
            cid = concerns.create(db, "room", 1, "Read from " + checkout, "Missing grant")
            concerns.record(db, "room", cid, 0, "watch", "No repository grant in view.", ["coding_run"])
        trial = RoomPolicyTrial(state, None, "unused")
        seen = []
        with patch("lantern.room_trial.ReviewerVendors"), patch("lantern.room_trial.Luna") as luna:
            luna.return_value.screen.return_value = {"escalate": False}
            for arm, text in (("compaction", "Summary"), ("max_fit", "Please continue"), ("batched", "Next")):
                wire = {"input": [{"type": "message", "role": "user", "content": text}]}
                trial.review_hidden(SimpleNamespace(scope="test"), supervisor, 417, "Research room", 1, arm, wire)
                facts = luna.return_value.screen.call_args.args[0]["host_facts"]
                receipts = facts["resource_evidence"]["lookups"]
                seen.append(next(record for lookup in receipts for record in lookup["records"]
                                 if any(d["path"] == checkout for d in record["deliveries"])))
        self.assertEqual([r["status"] for r in seen], ["approved"] * 3)
        self.assertEqual([r["approved_commit"] for r in seen], [tip] * 3)
