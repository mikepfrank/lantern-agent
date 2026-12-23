"""Bounded Unix-socket access to the operator's local MiniLM service."""

import json
import math
from pathlib import Path
import socket
import struct
import time

from .history_vectors import SemanticUnavailable


_FRAME_LIMIT = 512 * 1024
_TIMEOUT = 30
_DIMENSIONS = 384


def _timeout(peer, deadline):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError
    peer.settimeout(remaining)


def _read(peer, count, deadline):
    body = bytearray()
    while len(body) < count:
        _timeout(peer, deadline)
        chunk = peer.recv(min(65536, count - len(body)))
        if not chunk:
            raise ValueError("Incomplete encoder frame.")
        body.extend(chunk)
    return body


def receive_frame(peer, deadline):
    size, = struct.unpack("!I", _read(peer, 4, deadline))
    if not 1 <= size <= _FRAME_LIMIT:
        raise ValueError("Invalid encoder frame size.")
    return json.loads(_read(peer, size, deadline).decode("utf-8"))


def send_frame(peer, payload, deadline):
    body = json.dumps(payload, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")
    if len(body) > _FRAME_LIMIT:
        raise ValueError("Encoder frame exceeds the size limit.")
    _timeout(peer, deadline)
    peer.sendall(struct.pack("!I", len(body)) + body)


def _connect(path, deadline):
    if not hasattr(socket, "AF_UNIX"):
        raise SemanticUnavailable("This platform cannot reach the local history encoder socket.")
    peer = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        _timeout(peer, deadline)
        peer.connect(str(path))
        return peer
    except BaseException:
        peer.close()
        raise


class SocketEncoder:
    """Negotiate a model once per lookup; every response must match that identity."""

    def __init__(self, path, *, deadline=None):
        self.path = Path(path)
        self.deadline = deadline
        if not self.path.is_absolute():
            raise SemanticUnavailable("Set LANTERN_HISTORY_EMBEDDING_SOCKET to an absolute local socket path.")
        reply = self._request({"op": "identity"})
        identity = reply.get("identity")
        if (not isinstance(identity, str) or not 1 <= len(identity) <= 512 or not identity.isprintable()
                or type(reply.get("dimensions")) is not int or reply["dimensions"] != _DIMENSIONS):
            raise SemanticUnavailable("The local history encoder returned an invalid model identity or dimension.")
        self.identity = identity

    def _request(self, payload):
        deadline = time.monotonic() + _TIMEOUT
        if self.deadline is not None:
            # Live recall shares one short budget across negotiation and inference.
            deadline = min(deadline, self.deadline)
        try:
            with _connect(self.path, deadline) as peer:
                send_frame(peer, payload, deadline)
                reply = receive_frame(peer, deadline)
        except SemanticUnavailable:
            raise
        except OSError:
            raise SemanticUnavailable("The local history encoder is unavailable or timed out. Check its service and retry.") from None
        except (ValueError, RecursionError):
            raise SemanticUnavailable("The local history encoder returned an invalid or incomplete frame.") from None
        if not isinstance(reply, dict):
            raise SemanticUnavailable("The local history encoder returned an invalid reply.")
        if "error" in reply:
            if reply["error"] == "identity_changed":
                raise SemanticUnavailable("The local history encoder model changed during this lookup. Retry.")
            raise SemanticUnavailable("The local history encoder could not complete the request. Check its service.")
        return reply

    def encode(self, texts):
        if (not 1 <= len(texts) <= 16 or
                any(not isinstance(text, str) or not 1 <= len(text) <= 4096 for text in texts)):
            raise SemanticUnavailable("The local history encoder needs 1 to 16 bounded text inputs.")
        reply = self._request({"op": "encode", "identity": self.identity, "texts": texts})
        if reply.get("identity") != self.identity:
            raise SemanticUnavailable("The local history encoder model changed during this lookup. Retry.")
        vectors = reply.get("vectors")
        if not isinstance(vectors, list) or len(vectors) != len(texts):
            raise SemanticUnavailable("The local history encoder returned an incomplete batch.")
        try:
            for vector in vectors:
                if (not isinstance(vector, list) or len(vector) != _DIMENSIONS or
                        any(type(value) not in (int, float) for value in vector)):
                    raise ValueError
                length = math.hypot(*vector)
                if not length or not math.isfinite(length):
                    raise ValueError
        except (ValueError, OverflowError):
            raise SemanticUnavailable("The local history encoder returned an invalid 384-dimensional vector.") from None
        return vectors
