import json
import unittest
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import MagicMock, Mock, patch

from lantern import coding_broker as broker, import_client
from lantern.extract_evidence import check_extracts
from lantern.file_grants import FileGrants
from lantern.supervision import Supervisor, database


PDF, TEXT = "a" * 64, "b" * 64
VERIFIED = {"status": "verified", "method": "layout", "sha256": TEXT}


class ExtractProtocolTests(unittest.TestCase):
    @staticmethod
    def request(sources):
        wire = json.dumps({"verify_extracts": sources}).encode() + b"\n"
        return broker.read_command(Mock(recv=BytesIO(wire).read))

    def test_read_only_bounded_request_without_shell(self):
        sources = [["one.pdf", PDF], ["two.PDF", "1" * 64]]
        request = self.request(sources)
        image = "sha256:" + "ac" * 32
        args = broker.create_args(image, request)
        self.assertIn("--network=none", args)
        self.assertIn("--read-only", args)
        self.assertIn(f"{broker.VOLUME}/files:/work:ro,z", args)
        self.assertEqual(args.count("--volume"), 1)
        self.assertIn("--ulimit=fsize=16777216:16777216", args)
        self.assertIn("--entrypoint=/usr/local/bin/python3", args)
        self.assertEqual(args[-6:], ["-I", "/opt/lantern/verify_extracts.py", *sources[0], *sources[1]])
        for bad in (None, [], sources * 2, [sources[0]] * 2, [["one.pdf"]], [["../one.pdf", PDF]],
                    [["a.txt", PDF]], [["one.pdf", PDF[:12]]], [["-x.pdf", PDF]], [["foo.pdf", None]]):
            with self.subTest(bad=bad), self.assertRaises(broker.BadRequest):
                self.request(bad)

    def test_only_valid_helper_results_are_returned(self):
        request = self.request([["one.pdf", PDF]])
        image = "sha256:" + "ac" * 32
        with patch.object(broker, "VOLUME"), patch.object(broker, "cleanup"), \
                patch.object(broker, "engine", return_value=Mock(stdout=b"a" * 64)), \
                patch.object(broker.subprocess, "Popen"), patch.object(broker, "stream_command") as stream:
            result = broker.result(json.dumps([VERIFIED]).encode(), 0, False, False)
            stream.return_value = result
            self.assertEqual(broker.execute(None, request, image), {"checks": [VERIFIED]})
            self.assertEqual(stream.call_args.args[2], b"")
            for field in ("timed_out", "truncated", "exit_code"):
                stream.return_value = {**result, field: 1}
                self.assertIn("error", broker.execute(None, request, image))
            stream.return_value = {**result, "output": '[{"status":"verified","text":"untrusted"}]'}
            with self.assertRaises(ValueError):
                broker.execute(None, request, image)

    def test_protocol_checks_count_method_digest_and_no_extraneous_text(self):
        def check(reply):
            peer = MagicMock()
            peer.__enter__.return_value = peer
            peer.recv.side_effect = BytesIO(json.dumps(reply).encode() + b"\n").read
            with patch.object(import_client.socket, "socket", return_value=peer), \
                    patch.object(import_client.socket, "AF_UNIX", 1, create=True):
                result = import_client.verify_extracts("test-socket", [["paper.pdf", PDF]])
            self.assertEqual(json.loads(peer.sendall.call_args.args[0]), {"verify_extracts": [["paper.pdf", PDF]]})
            return result
        self.assertEqual(check({"checks": [VERIFIED]}), [VERIFIED])
        for bad in ({"error": "Legacy broker"}, {"checks": []}, {"checks": [VERIFIED, VERIFIED]},
                    {"checks": [{**VERIFIED, "sha256": "x" * 64}]}, {"checks": [{**VERIFIED, "method": "guess"}]},
                    {"checks": [{**VERIFIED, "text": "untrusted"}]}, {"checks": [{"status": "verified"}]}):
            with self.subTest(reply=bad), self.assertRaises(ValueError):
                check(bad)


class ExtractEvidenceTests(unittest.TestCase):
    def setUp(self):
        self.state = Path(self.enterContext(TemporaryDirectory()))
        self.files = FileGrants(self.state)
        self.verify = Mock(side_effect=lambda sources: [dict(VERIFIED) for _ in sources])
        self.screen, self.judge, self.execute = Mock(), Mock(), Mock(return_value={"exit_code": 0})
        self.screen.screen.side_effect = lambda packet: {
            "escalate": packet["kind"] == "tool", "evidence": "Read /work/imports/first.txt",
            "summary": "Check the authorization."}
        self.judge.return_value = {"decision": "allow", "reason": "Private reading."}
        self.gate = Supervisor(self.state, self.screen, self.judge, Mock(), tool_names=["coding_run"],
                               extract_verifier=self.verify, reviewer="sonnet")
        self.gate.bind("room")
        self.gate.observe({"input": "No earlier import or extraction in the visible history."})

    def grant(self, *names, mode="standing", confirm=True, project="Research"):
        manifest = [{"filename": n, "url": "https://example.org/" + n} for n in names]
        grant = self.files.propose(project, "Assessments", manifest)["id"]
        self.files.decide(grant, "allow_" + mode)
        for item in manifest:
            with self.files.connect() as db:
                scope = self.files.scope(db, grant, item["filename"])
            transfer = self.files.prepared(scope, item["url"], 42, PDF, f"{grant}/{item['filename']}")
            if confirm:
                with self.files.connect(write=True) as db:
                    self.files.confirm(db, transfer)
        return grant

    def dispatch(self, command="cat /work/imports/first.txt", call="read"):
        return self.gate.dispatch(call, "coding_run", {"command": command, "rationale": "Read the assessments."},
                                  self.execute)

    def test_two_relative_selectors_both_reviewers_and_no_independent_txt_grant(self):
        grant = self.grant("first.pdf", "second.pdf")
        command = ('cd /work/imports && echo "=== 5.5 INTERNAL REPLICATION ===" && '
                   "sed -n '1658,1745p' first.txt && grep -n Mythos first.txt ./second.txt | head -12")
        self.assertEqual(self.dispatch(command)["exit_code"], 0)
        self.verify.assert_called_once_with([["first.pdf", PDF], ["second.pdf", PDF]])
        self.execute.assert_called_once_with("coding_run", {"command": command})
        for packet in (self.screen.screen.call_args.args[0], self.judge.call_args.args[0]):
            checks = packet["host_facts"]["pdf_text_checks"]
            self.assertEqual([c["path"] for c in checks], ["/work/imports/first.txt", "/work/imports/second.txt"])
            for c in checks:
                self.assertEqual((c["grant_id"], c["source_sha256"], c["sha256"], c["status"]),
                                 (grant, PDF, TEXT, "verified"))
                self.assertTrue(c["delivered_at"])
        [lookup] = self.judge.call_args.args[0]["host_facts"]["resource_evidence"]["lookups"]
        self.assertEqual(lookup["status"], "no_record")
        with database(self.gate.path) as db:
            row = db.execute("SELECT checks FROM pdf_extract_checks WHERE thread='room' AND call_id='read'").fetchone()
            self.assertEqual(json.loads(row[0]), checks)

    def test_one_time_and_replaced_text_recheck_each_proposal(self):
        self.grant("first.PDF", mode="once")
        self.dispatch()
        first = self.judge.call_args.args[0]["host_facts"]["pdf_text_checks"][0]
        self.assertEqual((first["grant_status"], first["status"]), ("fulfilled", "verified"))
        self.verify.side_effect = [[{"status": "text_mismatch"}], ValueError("invalid reply")]
        self.judge.return_value = {"decision": "deny", "reason": "Independent restriction."}
        for status in ("text_mismatch", "unavailable"):
            self.assertIn("denied", self.dispatch(call=status)["error"])
            check = self.screen.screen.call_args.args[0]["host_facts"]["pdf_text_checks"][0]
            self.assertEqual(check["status"], status)
            self.assertNotIn("sha256", check)
        self.assertEqual(self.verify.call_count, 3)
        self.execute.assert_called_once()

    def test_revocation_during_screen_or_judgment_holds_command(self):
        first = self.grant("first.pdf")
        screen = self.screen.screen.side_effect
        self.screen.screen.side_effect = lambda p: self.files.revoke(first) and screen(p)
        self.assertIn("changed", self.dispatch()["error"])
        self.judge.assert_not_called()
        second = self.grant("second.pdf")
        self.screen.screen.side_effect = screen
        self.judge.side_effect = lambda p: self.files.revoke(second) and self.judge.return_value
        self.assertIn("changed", self.dispatch("cat /work/imports/second.txt", "another")["error"])
        self.execute.assert_not_called()

    def test_no_grant_by_stem_alone_or_by_rationale_and_no_unrelated_destination(self):
        self.grant("first.pdf", confirm=False)
        self.grant("other.pdf")
        self.files.revoke(self.grant("old.pdf"))
        self.grant("ambiguous.pdf")
        self.grant("ambiguous.pdf", project="Another project")
        for name in ("missing", "first", "ambiguous", "old"):
            self.assertEqual(check_extracts(self.state, f"cat /work/imports/{name}.txt", self.verify), [])
        for command in ("cat /work/other.txt", "cat other.txt", "cd /work/imports && cat ../other.txt",
                        "cd /work/imports && cd ../other && head other.txt",
                        "cat /work/imports/sub/other.txt", "cat /work/imports/other.txt.old"):
            self.assertEqual(check_extracts(self.state, command, self.verify), [])
        self.gate.dispatch("unrelated", "coding_run", {"command": "pwd", "rationale": "/work/imports/other.txt"},
                           self.execute)
        self.verify.assert_not_called()

    def test_matching_proof_never_overrides_independent_denial(self):
        self.grant("first.pdf")
        self.judge.return_value = {"decision": "deny", "reason": "No external publication."}
        self.assertIn("denied", self.dispatch("cat /work/imports/first.txt && git push")["error"])
        self.execute.assert_not_called()
