import hashlib
from io import BytesIO
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from unittest import TestCase, skipUnless
from unittest.mock import MagicMock, Mock, patch

from deploy.coding import receive_clone as receiver
from lantern import coding_broker as broker, import_client, repository_fetch as fetch
from lantern.clone_client import deliver_selection


REPO = "research/observation"
COMMIT = "1" * 40
FILES = {"empty": b"", "nested/observations.txt": b"one\r\ntwo\n",
         "nested/paper.pdf": bytes(range(256)) * 350}


def blob(path, data=b""):
    return {"path": path, "size_bytes": len(data),
            "sha": hashlib.sha1(f"blob {len(data)}\0".encode() + data).hexdigest()}


def header(files):
    return json.dumps({"repository": REPO, "commit": COMMIT, "files": files},
                      ensure_ascii=False, separators=(",", ":")).encode() + b"\n"


PAYLOAD = header([blob(*item) for item in FILES.items()]) + b"".join(FILES.values())
DIGEST = hashlib.sha256(PAYLOAD).hexdigest()
DEST = f"/work/selections/{REPO}/{COMMIT}/{DIGEST}"


class SelectionProtocolTests(TestCase):
    def test_limits_agree_with_public_fetcher(self):
        self.assertEqual(receiver.HEADER_LIMIT, fetch.MAX_HEADER_BYTES)
        self.assertEqual(receiver.FILE_LIMIT, fetch.MAX_FILE_BYTES)
        self.assertEqual(receiver.FILE_COUNT, fetch.MAX_FILES)
        self.assertEqual(receiver.SELECTION_LIMIT, fetch.MAX_TOTAL_BYTES)
        self.assertEqual(broker.SELECTION_LIMIT, fetch.MAX_HEADER_BYTES + fetch.MAX_TOTAL_BYTES)

    def test_fixed_frame_mount_and_receiver_arguments(self):
        def request(**fields):
            msg = {"selection_repo": REPO, "commit": COMMIT, "sha256": DIGEST, **fields}
            return broker.read_command(Mock(recv=BytesIO(json.dumps(msg).encode() + b"\n").read))
        selection = request()
        self.assertIsInstance(selection, broker.RepoSelection)
        args = broker.create_args("sha256:" + DIGEST, selection)
        self.assertIn("--network=none", args)
        self.assertIn("--user=65532:65532", args)
        self.assertEqual(args.count("--volume"), 1)
        self.assertIn(f"--ulimit=fsize={fetch.MAX_FILE_BYTES}:{fetch.MAX_FILE_BYTES}", args)
        self.assertEqual(args[-5:], ["/opt/lantern/receive_clone.py", "--selection", REPO, COMMIT, DIGEST])
        for fields in ({"selection_repo": "../private"}, {"commit": "main"},
                       {"sha256": DIGEST[:12]}, {"clone_repo": REPO}, {"path": "/tmp"}):
            with self.subTest(fields=fields), self.assertRaises(broker.BadRequest):
                request(**fields)

    def test_client_requires_bound_receipt(self):
        def invoke(body):
            client = MagicMock()
            client.__enter__.return_value = client
            client.recv.side_effect = BytesIO(json.dumps(body).encode() + b"\n").read
            with patch.object(import_client.socket, "socket", return_value=client), \
                    patch.object(import_client.socket, "AF_UNIX", 1, create=True):
                result = deliver_selection("test.sock", REPO, COMMIT, DIGEST)
            self.assertEqual(json.loads(client.sendall.call_args.args[0]),
                             {"selection_repo": REPO, "commit": COMMIT, "sha256": DIGEST})
            return result
        for body in ({"status": "imported", "path": DEST}, {"status": "already_present", "path": DEST},
                     {"error": "bad manifest", "definitive": True}, {"error": "try again"}):
            self.assertEqual(invoke(body), body)
        self.assertIn("error", invoke({"status": "imported", "path": DEST + "/other"}))
        self.assertNotIn("definitive", invoke({"error": "bad manifest", "definitive": "yes"}))

    def test_invalid_manifest_paths_counts_sizes_and_identity(self):
        def parse(data):
            return receiver.selection_manifest(data, REPO, COMMIT, DIGEST)

        for path in ("", ".", "..", "dir/../x", ".git/config", "x/.GiT/Hooks", "x/./y",
                     "x//y", "/absolute", "a\\b", "x/", "a\nb", "a\x00b", "a/" * 24 + "b",
                     "a" * 256, "a" * 210 + "/" + "a" * 174, "\u03bb" * 128):
            with self.subTest(path=path), self.assertRaises(ValueError):
                parse(header([blob(path)]))
        for files in ([], [blob("x"), blob("x")], [blob("x"), blob("x/y")], [blob("z"), blob("a")],
                      [blob("a") | {"size_bytes": True}], [blob("a") | {"sha": "?" * 40}],
                      [blob("a") | {"size_bytes": -1}], [blob("a") | {"mode": "120000"}],
                      [blob("x") | {"size_bytes": receiver.FILE_LIMIT + 1}],
                      [blob(str(i)) | {"size_bytes": receiver.FILE_LIMIT} for i in range(5)],
                      [blob(f"x{i:02}") for i in range(65)]):
            with self.subTest(files=files[:2]), self.assertRaises(ValueError):
                parse(header(files))
        valid = header([blob("test")])
        for data in (valid.replace(REPO.encode(), b"other/repo"), valid.replace(COMMIT.encode(), b"a" * 40),
                     valid[:-1], b'{"commit":"bad",' + valid[1:], b" " * receiver.HEADER_LIMIT + valid):
            with self.assertRaises(ValueError):
                parse(data)

    def test_raw_blobs_and_full_stream_checks(self):
        def write(data, digest=None):
            with TemporaryDirectory() as tmp:
                receiver.write_selection(BytesIO(data), Path(tmp), REPO, COMMIT,
                                         digest or hashlib.sha256(data).hexdigest())
                for name, expected in FILES.items():
                    self.assertEqual((Path(tmp) / name).read_bytes(), expected)

        write(PAYLOAD)
        for data in (PAYLOAD[:-1], PAYLOAD + b"a", PAYLOAD[:-1] + b"x"):
            with self.assertRaises(receiver.BadPack):
                write(data)
        with self.assertRaises(receiver.BadPack):
            write(PAYLOAD, "0" * 64)


@skipUnless(sys.platform == "linux", "Descriptor-relative, no-replace operations require Linux")
class SelectionDeliveryTests(TestCase):
    def setUp(self):
        self.volume = Path(self.enterContext(TemporaryDirectory()))
        (self.volume / "files").mkdir()
        (self.volume / "clone-stage").mkdir()
        self.root = self.volume / "files" / DEST.removeprefix("/work/")

    def receive(self, data=PAYLOAD):
        return receiver.receive(BytesIO(data), self.volume, REPO, COMMIT, hashlib.sha256(data).hexdigest(),
                                selection=True)

    def test_atomic_failure_cleanup_and_retry(self):
        with patch.object(receiver, "git", side_effect=AssertionError):
            self.assertEqual(self.receive(PAYLOAD[:-1]), receiver.BAD_PACK)
            self.assertEqual(list((self.volume / "files").iterdir()), [])
            self.assertEqual(list((self.volume / "clone-stage").iterdir()), [])
            self.assertEqual(self.receive(), receiver.CLONED)
            self.assertEqual(self.receive(), receiver.ALREADY_PRESENT)
        for name, expected in FILES.items():
            actual = self.root / name
            self.assertEqual(actual.read_bytes(), expected)
            self.assertFalse(actual.stat().st_mode & 0o111)
        (self.root / "empty").write_bytes(b"edit")
        self.assertEqual(self.receive(), receiver.OCCUPIED)
        self.assertEqual((self.root / "empty").read_bytes(), b"edit")

    def test_does_not_trust_links_or_preexisting_empty_directories(self):
        selections = self.volume / "files/selections"
        selections.symlink_to(self.volume / "clone-stage", target_is_directory=True)
        self.assertEqual(self.receive(), receiver.OCCUPIED)
        selections.unlink()
        self.root.mkdir(parents=True)
        self.assertEqual(self.receive(), receiver.OCCUPIED)
        self.root.rmdir()
        self.assertEqual(self.receive(), receiver.CLONED)
        path = self.root / "empty"
        os.link(path, self.volume / "other")
        self.assertEqual(self.receive(), receiver.OCCUPIED)
        path.unlink()
        path.symlink_to(self.volume / "other")
        self.assertEqual(self.receive(), receiver.OCCUPIED)

    def test_broker_streams_only_verified_selection_and_translates_statuses(self):
        request = broker.clone_request(REPO, COMMIT, DIGEST, selection=True)
        spool = self.volume / DIGEST
        spool.write_bytes(PAYLOAD)
        with patch.object(broker, "CLONE_PACKS", self.volume), patch.object(broker, "VOLUME"), \
                patch.object(broker, "cleanup"), patch.object(broker, "engine", return_value=Mock(stdout=b"1"*64)), \
                patch.object(broker.subprocess, "Popen"), patch.object(broker, "stream_command") as stream:
            for code in (0, 10, 11, 12, 13):
                def consume(conn, proc, chunks, **options):
                    self.assertFalse(options["append_newline"])
                    self.assertEqual(b"".join(chunks), PAYLOAD)
                    return {"exit_code": code, "timed_out": False, "truncated": False}
                stream.side_effect = consume
                answer = broker.execute(None, request, "sha256:" + DIGEST)
                if code in (0, 10):
                    self.assertEqual(answer, {"status": "imported" if code == 0 else "already_present", "path": DEST})
                else:
                    self.assertIn("error", answer)
                    self.assertEqual(answer.get("definitive", False), code in (11, 12))
            spool.write_bytes(b"corrupt")
            with self.assertRaisesRegex(broker.BadRequest, "SHA-256"):
                broker.execute(None, request, "sha256:" + DIGEST)
