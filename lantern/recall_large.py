"""Bounded OpenAI embeddings and per-record semantic retrieval for the private trial."""

from array import array
import base64
from concurrent.futures import Future
from contextlib import closing
import http.client
import json
import math
import socket
import sys
from threading import Thread
from time import monotonic

from . import history_hosted
from .history_vectors import SemanticUnavailable
from .recall_meter import spend
from .history_selection import hosted_safe_text


_dot = getattr(math, "sumprod", lambda a, b: math.fsum(x*y for x, y in zip(a, b, strict=True)))


MODEL = "text-embedding-3-large"
DIMENSIONS = 3072
LIMIT = 20
_TIMEOUT = 20.
_MAX_RESPONSE = 4 * 1024 * 1024
_MAX_INPUTS = 128
_MAX_BATCH_BYTES = 250_000


def _remaining(deadline):
    seconds = deadline - monotonic()
    if seconds <= 0 or not math.isfinite(seconds):
        raise SemanticUnavailable("OpenAI request deadline reached.")
    return seconds


def _post(key, body, deadline, *, path, max_response):
    """Bound the whole call, including DNS and response reads across multiple packets."""
    if (path not in ("/v1/embeddings", "/v1/responses") or type(max_response) is not int
            or not 0 < max_response <= _MAX_RESPONSE):
        raise SemanticUnavailable("Invalid OpenAI request configuration.")
    result = Future()
    try:
        conn = http.client.HTTPSConnection("api.openai.com", timeout=_remaining(deadline))
    except OSError:
        raise SemanticUnavailable("Could not initialize the OpenAI connection.") from None

    def send():
        try:
            with closing(conn):
                conn.connect()
                conn.sock.settimeout(_remaining(deadline))
                conn.request("POST", path, body=body,
                             headers={"Content-Type": "application/json", "Authorization": "Bearer " + key})
                with conn.getresponse() as response:
                    if response.status != 200:
                        status = response.status
                        code = status if type(status) is int and 100 <= status <= 599 else "invalid"
                        raise SemanticUnavailable(f"OpenAI returned HTTP {code}.")
                    raw = response.read(max_response + 1)
                if len(raw) > max_response:
                    raise SemanticUnavailable("Oversized OpenAI response.")
            result.set_result(raw)
        except SemanticUnavailable as exc:
            result.set_exception(exc)
        except Exception:
            result.set_exception(SemanticUnavailable("Could not read the OpenAI response."))

    Thread(target=send, name="recall-openai", daemon=True).start()
    try:
        return result.result(timeout=max(0., deadline - monotonic()))
    except TimeoutError:
        # A stalled lookup cannot send after the deadline. Interrupt a connected peer.
        peer = conn.sock
        if peer is not None:
            try:
                peer.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
        raise SemanticUnavailable("OpenAI request deadline reached.") from None


def _request(key, body, deadline):
    raw = _post(key, body, deadline, path="/v1/embeddings", max_response=_MAX_RESPONSE)
    try:
        return json.loads(raw)
    except (ValueError, RecursionError):
        raise SemanticUnavailable("Invalid embedding response.") from None


def _vectors(data, count):
    if not isinstance(data, list) or len(data) != count:
        raise SemanticUnavailable("Incomplete embedding response.")
    vectors = [None] * count
    for item in data:
        if not isinstance(item, dict):
            raise SemanticUnavailable("Invalid embedding entry.")
        i, encoded = item.get("index"), item.get("embedding")
        if type(i) is not int or not 0 <= i < count or vectors[i] is not None:
            raise SemanticUnavailable("Invalid embedding batch indexes.")
        if not isinstance(encoded, str) or len(encoded) != ((DIMENSIONS * 4 + 2) // 3) * 4:
            raise SemanticUnavailable("Invalid embedding dimensions.")
        try:
            raw = base64.b64decode(encoded, validate=True)
        except ValueError:
            raise SemanticUnavailable("Invalid embedding encoding.") from None
        if len(raw) != DIMENSIONS * 4:
            raise SemanticUnavailable("Invalid embedding dimensions.")
        vector = array("f", raw)
        if sys.byteorder != "little":
            vector.byteswap()
        norm = math.hypot(*vector)
        if not math.isclose(norm, 1., abs_tol=.001):
            raise SemanticUnavailable("Invalid embedding vector.")
        vectors[i] = array("f", (x / norm for x in vector))
    return vectors


def _input_size(text):
    if not isinstance(text, str) or not text.strip() or len(text) > 4096 or not hosted_safe_text(text):
        raise SemanticUnavailable("Ineligible embedding input.")
    try:
        size = len(text.encode("utf-8"))
    except UnicodeError:
        raise SemanticUnavailable("Invalid Unicode embedding input.") from None
    if size > 8192:
        raise SemanticUnavailable("Oversized embedding input.")
    return size


def _batches(inputs):
    """UTF-8 bytes conservatively bound both input tokens and batch tokens."""
    batch, size = [], 0
    for text, length in inputs:
        if len(batch) == _MAX_INPUTS or size + length > _MAX_BATCH_BYTES:
            yield batch, size
            batch, size = [], 0
        batch.append(text)
        size += length
    if batch:
        yield batch, size


class LargeEncoder:
    identity = f"openai:{MODEL}:{DIMENSIONS}:v1"

    def __init__(self, state, thread, *, deadline=None, purpose="manual"):
        self.state, self.thread = state, thread
        self.purpose, self.deadline = purpose, deadline

    def encode(self, texts):
        if self.deadline is not None:
            _remaining(self.deadline)
        if isinstance(texts, (str, bytes)):
            raise SemanticUnavailable("Provide a batch of eligible embedding inputs.")
        # Check the entire batch before sending any text. The caller also screens
        # source provenance and permissions before selecting individual passages.
        inputs = [(s, _input_size(s)) for s in texts]
        if not inputs:
            return []
        key = history_hosted._read_key()
        vectors = []
        for batch, size in _batches(inputs):
            body = json.dumps({"model": MODEL, "input": batch, "encoding_format": "base64"},
                              ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            deadline = monotonic() + _TIMEOUT
            if self.deadline is not None:
                deadline = min(deadline, self.deadline)
            _remaining(deadline)
            with spend(self.state, self.thread, self.purpose, "embedding",
                       input_bytes=size, max_output=0, deadline=deadline) as receipt:
                reply = _request(key, body, deadline)
                if not isinstance(reply, dict) or reply.get("model") != MODEL:
                    raise SemanticUnavailable("Unexpected embedding model.")
                usage = reply.get("usage")
                tokens = usage.get("prompt_tokens") if isinstance(usage, dict) else None
                if type(tokens) is not int or not 0 < tokens <= size:
                    raise SemanticUnavailable("Missing or invalid embedding usage.")
                receipt.usage(tokens, 0)
                total = usage.get("total_tokens", tokens)
                if type(total) is not int or total != tokens:
                    raise SemanticUnavailable("Inconsistent embedding usage.")
                vectors.extend(_vectors(reply.get("data"), len(batch)))
            _remaining(deadline)
        return vectors


def rank(rows, vector_for_text, target, limit=LIMIT):
    """Rank cached unit vectors by cosine, keeping the best passage per source."""
    if type(limit) is not int or not 1 <= limit <= LIMIT:
        raise ValueError("Choose between 1 and 20 distinct historical records.")
    scores, best = {}, {}
    for row in rows:
        text, ref = row["text"], row["ref"]
        if text not in scores:
            vector = vector_for_text.get(text)
            if vector is None:
                continue
            if not target or len(vector) != len(target):
                raise SemanticUnavailable("Mismatched embedding dimensions.")
            value = _dot(target, vector)
            if not math.isfinite(value) or abs(value) > 1.00001:
                raise SemanticUnavailable("Invalid embedding similarity.")
            scores[text] = max(-1., min(1., value))
        score = scores[text]
        order = -score, ref, row.get("offset", 0)
        if ref not in best or order < best[ref][0]:
            best[ref] = (order, row)
    return [dict(row, similarity=-order[0]) for order, row in sorted(best.values())[:limit]]
