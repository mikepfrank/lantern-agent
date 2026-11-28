from contextlib import closing
import io
import os
from pathlib import Path
import socket
import stat
import struct
import subprocess
import sys
from tempfile import TemporaryDirectory
import threading
from time import monotonic
import unittest
from unittest.mock import Mock, patch

from lantern import history_encoder_service as service
from lantern.history_encoder_client import SocketEncoder, receive_frame, send_frame


class BufferedPeer:
    """Fragmented request bytes, plus the single reply written by the service."""

    def __init__(self, data=b""):
        self.data = io.BytesIO(data)
        self.sent = b""

    def recv(self, size):
        return self.data.read(min(37, size))

    def sendall(self, data):
        self.sent = data

    def settimeout(self, seconds):
        assert 0 < seconds <= 30


def exchange(server, payload):
    peer = BufferedPeer()
    send_frame(peer, payload, monotonic() + 5)
    incoming = BufferedPeer(peer.sent)
    server.handle(incoming)
    return receive_frame(BufferedPeer(incoming.sent), monotonic() + 5)


class EncoderServiceTests(unittest.TestCase):
    def test_lazy_model_load_then_reuse_with_raw_ordered_vectors(self):
        model = Mock(identity="local-test-model")
        inputs = ["first", "second"]
        values = [[2.0] * 384, [-3.0] * 384]
        model.encode.return_value = values
        with patch.object(service, "_local_model", return_value=model) as load:
            server = service.EncoderService()
            for request in (None, {}, {"op": "identity", "texts": ["extra"]},
                            {"op": "encode", "identity": "id", "texts": []},
                            {"op": "encode", "identity": "id", "texts": ["x"] * 17},
                            {"op": "encode", "identity": "id", "texts": ["x" * 4097]},
                            {"op": "encode", "identity": "id", "texts": [False]}):
                self.assertEqual(exchange(server, request), {"error": "invalid_request"})
            load.assert_not_called()
            self.assertEqual(exchange(server, {"op": "identity"}), {"identity": model.identity, "dimensions": 384})
            request = {"op": "encode", "identity": "old", "texts": inputs}
            self.assertEqual(exchange(server, request), {"error": "identity_changed"})
            model.encode.assert_not_called()
            self.assertEqual(exchange(server, {**request, "identity": model.identity}),
                             {"identity": model.identity, "vectors": values})
            model.encode.assert_called_once_with(inputs)
            load.assert_called_once_with()

    def test_errors_are_private_and_retryable(self):
        model = Mock(identity="local")
        secret = "test text that cannot appear in a diagnostic"
        with patch.object(service, "_local_model", side_effect=[RuntimeError(secret), model]):
            server = service.EncoderService()
            self.assertEqual(exchange(server, {"op": "identity"}), {"error": "model_unavailable"})
            self.assertEqual(exchange(server, {"op": "identity"})["identity"], "local")
            request = {"op": "encode", "identity": "local", "texts": [secret]}
            model.encode.side_effect = [RuntimeError(secret), [], [[1.0]], [[0.0] * 384],
                                        [[float("nan")] * 384], [[2.0] * 384]]
            for _ in range(5):
                self.assertEqual(exchange(server, request), {"error": "model_unavailable"})
            self.assertEqual(exchange(server, request)["vectors"][0][0], 2)

    def test_invalid_frames_are_bounded_and_do_not_load_the_model(self):
        server = service.EncoderService()
        with patch.object(service, "_local_model") as load:
            for raw in (b"", b"\x00\x00", struct.pack("!I", 512 * 1024 + 1),
                        struct.pack("!I", 200) + b"{}", struct.pack("!I", 1) + b"\xff"):
                peer = BufferedPeer(raw)
                server.handle(peer)
                self.assertEqual(receive_frame(BufferedPeer(peer.sent), monotonic() + 5), {"error": "invalid_request"})
            load.assert_not_called()

    @unittest.skipUnless(hasattr(socket, "AF_UNIX"), "requires Unix stream sockets")
    def test_private_standalone_socket_serves_client_and_preserves_existing_paths(self):
        with TemporaryDirectory() as directory:
            path = Path(directory, "model.sock")
            with service._listener(path) as listener:
                self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
                with self.assertRaises(OSError), service._listener(path):
                    pass
                server = service.EncoderService()
                model = Mock(identity="local")
                model.encode.return_value = [[2.0] * 384]

                def handle_two_connections():
                    for _ in range(2):
                        peer, _ = listener.accept()
                        with closing(peer):
                            server.handle(peer)

                with patch.object(service, "_local_model", return_value=model):
                    thread = threading.Thread(target=handle_two_connections, daemon=True)
                    thread.start()
                    encoder = SocketEncoder(path)
                    self.assertEqual(encoder.encode(["sample"]), model.encode.return_value)
                    thread.join(5)
                    self.assertFalse(thread.is_alive())
            self.assertFalse(path.exists())

    @unittest.skipUnless(hasattr(socket, "AF_UNIX") and os.name == "posix", "requires Unix fd inheritance")
    def test_systemd_passed_listener_starts_without_model_or_room_state(self):
        with TemporaryDirectory() as directory, socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
            path = str(Path(directory, "systemd.sock"))
            listener.bind(path)
            listener.listen(1)
            fd = listener.fileno()
            activate = ("import os,sys; from lantern.history_encoder_service import main; "
                        "os.dup2(int(sys.argv[1]),3); os.environ['LISTEN_PID']=str(os.getpid()); main([])")
            with subprocess.Popen([sys.executable, "-B", "-c", activate, str(fd)], pass_fds=(fd,),
                                  env={**os.environ, "LISTEN_FDS": "1", "LANTERN_HISTORY_EMBEDDING_MODEL": ""},
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE) as child:
                try:
                    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as peer:
                        peer.connect(path)
                        send_frame(peer, {"op": "identity"}, monotonic() + 5)
                        self.assertEqual(receive_frame(peer, monotonic() + 5), {"error": "model_unavailable"})
                finally:
                    child.terminate()
                    stdout, stderr = child.communicate(timeout=5)
                self.assertEqual((stdout, stderr), (b"", b""))

    @unittest.skipUnless(os.getenv("LANTERN_HISTORY_EMBEDDING_MODEL"), "Optional local MiniLM model is not configured")
    def test_real_model_vectors_match_direct_inference_through_framing(self):
        server = service.EncoderService()
        identity = exchange(server, {"op": "identity"})["identity"]
        texts = ["What made the milk go bad?", "The refrigerator stopped working so the dairy spoiled."]
        response = exchange(server, {"op": "encode", "identity": identity, "texts": texts})
        self.assertEqual(response["identity"], identity)
        self.assertEqual(response["vectors"], [vector.tolist() for vector in server.model.encode(texts)])
