"""Serve local MiniLM embeddings on a private Unix socket."""

import argparse
from contextlib import contextmanager
import math
import os
from pathlib import Path
import socket
from time import monotonic

from .history_encoder_client import receive_frame, send_frame
from .history_vectors import _local_model


_DIMENSIONS = 384
_IO_SECONDS = 5


class EncoderService:
    def __init__(self):
        self.model = None

    def reply(self, request):
        if not isinstance(request, dict):
            return {"error": "invalid_request"}
        if request.get("op") == "encode":
            texts = request.get("texts")
            identity = request.get("identity")
            if (request.keys() != {"op", "identity", "texts"}
                    or not isinstance(identity, str) or not 1 <= len(identity) <= 512
                    or not isinstance(texts, list) or not 1 <= len(texts) <= 16
                    or any(not isinstance(t, str) or not 1 <= len(t) <= 4096 for t in texts)):
                return {"error": "invalid_request"}
        elif request != {"op": "identity"}:
            return {"error": "invalid_request"}

        try:
            if self.model is None:
                self.model = _local_model()
            if request["op"] == "identity":
                return {"identity": self.model.identity, "dimensions": _DIMENSIONS}
            if self.model.identity != identity:
                return {"error": "identity_changed"}
            # Leave normalization to the retrieval caller, just as for in-process MiniLM.
            vectors = [[float(v) for v in raw] for raw in self.model.encode(texts)]
            if len(vectors) != len(texts) or any(len(v) != _DIMENSIONS for v in vectors):
                return {"error": "model_unavailable"}
            for vector in vectors:
                norm = math.hypot(*vector)
                if not math.isfinite(norm) or not norm:
                    return {"error": "model_unavailable"}
            return {"identity": self.model.identity, "vectors": vectors}
        except Exception:
            # Native runtime errors can include inputs and file paths. Only emit the public code.
            return {"error": "model_unavailable"}

    def handle(self, peer):
        try:
            request = receive_frame(peer, monotonic() + _IO_SECONDS)
        except (OSError, ValueError, RecursionError):
            response = {"error": "invalid_request"}
        else:
            response = self.reply(request)
        try:
            send_frame(peer, response, monotonic() + _IO_SECONDS)
        except (OSError, ValueError):
            pass  # A disconnected or stalled client must not prevent the next accept.


@contextmanager
def _listener(path):
    if not hasattr(socket, "AF_UNIX"):
        raise SystemExit("The embedding service requires Unix sockets.")
    if path is None:
        if os.environ.get("LISTEN_PID") != str(os.getpid()) or os.environ.get("LISTEN_FDS") != "1":
            raise SystemExit("Expected one listening Unix socket from systemd.")
        with socket.socket(fileno=3) as listener:
            if (listener.family != socket.AF_UNIX or listener.type != socket.SOCK_STREAM
                    or not listener.getsockopt(socket.SOL_SOCKET, socket.SO_ACCEPTCONN)):
                raise SystemExit("The activation descriptor must be a listening Unix stream socket.")
            yield listener
        return

    if not path.is_absolute():
        raise SystemExit("Use an absolute path in a private directory for --socket.")
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
        previous = os.umask(0o177)
        try:
            listener.bind(str(path))
        finally:
            os.umask(previous)
        try:
            listener.listen(8)
            yield listener
        finally:
            path.unlink(missing_ok=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--socket", type=Path, help="Bind a standalone private Unix socket instead of using systemd.")
    args = parser.parse_args(argv)
    service = EncoderService()
    with _listener(args.socket) as listener:
        try:
            while True:
                peer, _ = listener.accept()
                with peer:
                    service.handle(peer)
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
