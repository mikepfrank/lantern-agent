from contextlib import contextmanager, ExitStack
import os
from pathlib import Path
import socket
import struct
from tempfile import TemporaryDirectory
import threading
import time
import unittest
from unittest.mock import patch

from lantern.chat_store import ChatStore
from lantern.history import history_tool
from lantern import history_encoder_client as client
from lantern.history_vectors import SemanticUnavailable


@contextmanager
def fixture_service(path, answer):
    """Use the deployed transport on Unix; on Windows override only socket connection setup."""
    family = getattr(socket, "AF_UNIX", socket.AF_INET)
    address = str(path) if family != socket.AF_INET else ("127.0.0.1", 0)
    with ExitStack() as resources:
        listener = resources.enter_context(socket.socket(family, socket.SOCK_STREAM))
        listener.bind(address)
        listener.listen()
        listener.settimeout(.1)
        if family == socket.AF_INET:
            def connect(_, deadline):
                return socket.create_connection(listener.getsockname(), timeout=min(2, deadline - time.monotonic()))
            resources.enter_context(patch.object(client, "_connect", connect))
        stop = threading.Event()
        errors = []

        def serve():
            try:
                while not stop.is_set():
                    try:
                        peer, _ = listener.accept()
                    except TimeoutError:
                        continue
                    with peer:
                        deadline = time.monotonic() + 3
                        request = client.receive_frame(peer, deadline)
                        client.send_frame(peer, answer(request), deadline)
            except Exception as exc:
                errors.append(exc)

        server = threading.Thread(target=serve, daemon=True)
        server.start()
        try:
            yield
        finally:
            stop.set()
            server.join(4)
            if errors:
                raise errors[0]
            if server.is_alive():
                raise AssertionError("The fixture encoder did not exit")


@contextmanager
def socket_pair():
    # Windows creates an internal loopback listener for socketpair; bound that accept too.
    previous = socket.getdefaulttimeout()
    try:
        socket.setdefaulttimeout(2)
        sender, receiver = socket.socketpair()
    finally:
        socket.setdefaulttimeout(previous)
    with sender, receiver:
        yield sender, receiver


class HistoryEncoderClientTests(unittest.TestCase):
    def setUp(self):
        self.state = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.path = self.state / "encoder.sock"
        self.enterContext(patch.dict(os.environ, LANTERN_HISTORY_EMBEDDING_SOCKET=str(self.path),
                                     LANTERN_HISTORY_SHADOW=""))
        self.store = ChatStore(self.state)
        event = self.store.submit("The café bicycle wheel was repaired.")
        self.ref = f"room:{event}"
        batch = self.store.claim()
        self.store.bind_thread(batch.id, "fixture-room")
        self.store.complete(batch.id, "Recorded.")
        self.assertTrue(self.tool("history_mark", {"ref": self.ref})["marked"])

    def tool(self, name, arguments):
        return history_tool(self.state, "fixture-room", name, arguments)

    def test_ordinary_history_tool_negotiates_each_query_and_reuses_the_same_model_cache(self):
        identity = "fixture-a"
        calls = []
        vector = [1] + [0] * 383

        def answer(request):
            calls.append(request)
            if request["op"] == "identity":
                return {"identity": identity, "dimensions": 384}
            self.assertEqual(request["identity"], identity)
            return {"identity": identity, "vectors": [vector for _ in request["texts"]]}

        with fixture_service(self.path, answer), patch("lantern.history_vectors._local_model") as native:
            for identity, expected_new in [("fixture-a", 1), ("fixture-a", 0), ("fixture-b", 1)]:
                calls.clear()
                result = self.tool("history_semantic_search", {"query": "What fixed the wheel?"})
                self.assertEqual(result["matches"][0]["ref"], self.ref)
                self.assertEqual(result["semantic"]["new_vectors"], expected_new)
                self.assertEqual(result["semantic"]["model"], identity)
                self.assertEqual(calls[0], {"op": "identity"})
                self.assertEqual(len(calls), 2 + expected_new)
            native.assert_not_called()

    def test_identity_change_during_indexing_fails_cleanly_and_next_lookup_retries(self):
        changed = False
        def answer(request):
            nonlocal changed
            if request["op"] == "identity":
                return {"identity": "new" if changed else "old", "dimensions": 384}
            if request["texts"] != ["wheel"] and not changed:
                changed = True
                return {"identity": "new", "vectors": [[1] * 384]}
            return {"identity": request["identity"], "vectors": [[1] * 384]}

        with fixture_service(self.path, answer):
            self.assertIn("changed during", self.tool("history_semantic_search", {"query": "wheel"})["error"])
            after = self.tool("history_semantic_search", {"query": "wheel"})
            self.assertEqual((after["semantic"]["model"], after["semantic"]["new_vectors"]), ("new", 1))

    def test_socket_failure_has_no_native_fallback_and_bad_vectors_are_rejected(self):
        with patch.object(client, "_connect", side_effect=OSError), patch("lantern.history_vectors._local_model") as native:
            self.assertIn("local history encoder is unavailable", self.tool("history_semantic_search", {"query": "q"})["error"])
            native.assert_not_called()
        with self.assertRaisesRegex(SemanticUnavailable, "absolute"):
            client.SocketEncoder("relative-path")
        with patch.object(client.SocketEncoder, "_request", return_value={"identity": "x", "dimensions": 384}):
            encoder = client.SocketEncoder(self.path)
        for bad in ([1] * 383, [0] * 384, [True] * 384, [float("nan")] * 384, [1e308] * 384):
            with patch.object(encoder, "_request", return_value={"identity": "x", "vectors": [bad]}):
                with self.assertRaisesRegex(SemanticUnavailable, "384-dimensional"):
                    encoder.encode(["a"])
        with patch.object(encoder, "_request") as request:
            with self.assertRaises(SemanticUnavailable):
                encoder.encode(["x" * 4097])
            request.assert_not_called()

    def test_framing_rejects_oversize_incomplete_and_stalled_responses(self):
        for payload in (struct.pack("!I", 512 * 1024 + 1), struct.pack("!I", 3) + b"{"):
            with socket_pair() as (sender, receiver):
                sender.sendall(payload)
                sender.shutdown(socket.SHUT_WR)
                with self.assertRaises(ValueError):
                    client.receive_frame(receiver, time.monotonic() + 2)
        with socket_pair() as (sender, receiver):
            sender.sendall(struct.pack("!I", 10))
            with self.assertRaises(TimeoutError):
                client.receive_frame(receiver, time.monotonic() + .05)
