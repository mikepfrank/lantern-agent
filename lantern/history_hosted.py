"""Operator-provisioned OpenAI embeddings for the private history shadow comparison."""

from contextlib import closing
from decimal import Decimal
import http.client
from itertools import islice
import json
import math
import os
from pathlib import Path

from .history_vectors import SemanticUnavailable


MODEL = "text-embedding-3-small"
DIMENSIONS = 1536
KEY_FILE = "LANTERN_HISTORY_OPENAI_KEY_FILE"
_MAX_RESPONSE = 1024 * 1024
# Standard synchronous rate, USD per million input tokens.
# https://developers.openai.com/api/docs/models/text-embedding-3-small
USD_PER_MILLION = Decimal("0.02")


class _HTTPRejection(SemanticUnavailable):
    def __init__(self, status):
        self.code = f"http_{status}" if type(status) is int and 100 <= status <= 599 else "invalid_response"
        super().__init__(f"The embedding API returned {self.code}.")


def _read_key():
    path = Path(os.environ.get(KEY_FILE, ""))
    if not path.is_absolute():
        raise SemanticUnavailable(f"Set {KEY_FILE} to the dedicated embedding credential file.")
    try:
        with path.open("rb") as handle:
            raw = handle.read(4097)
        key = raw.decode("ascii").strip()
        if len(raw) > 4096 or not key or any(not 33 <= ord(ch) <= 126 for ch in key):
            raise ValueError
    except (OSError, ValueError):
        raise SemanticUnavailable("The dedicated embedding credential is unreadable or invalid.") from None
    return key


def _request(key, body):
    # Direct TLS to the single API origin. Never forward the bearer key on a redirect.
    with closing(http.client.HTTPSConnection("api.openai.com", timeout=20)) as conn:
        conn.request("POST", "/v1/embeddings", body=body,
                     headers={"Content-Type": "application/json", "Authorization": "Bearer " + key})
        with conn.getresponse() as response:
            if response.status != 200:
                raise _HTTPRejection(response.status)
            raw = response.read(_MAX_RESPONSE + 1)
    if len(raw) > _MAX_RESPONSE:
        raise SemanticUnavailable("The embedding API response exceeded the size limit.")
    return json.loads(raw)


def _ordered_vectors(data, count):
    if not isinstance(data, list) or len(data) != count:
        raise SemanticUnavailable("The embedding API returned an incomplete batch.")
    vectors = [None] * count
    for item in data:
        if not isinstance(item, dict):
            raise SemanticUnavailable("The embedding API returned an invalid embedding.")
        index, vector = item.get("index"), item.get("embedding")
        if type(index) is not int or not 0 <= index < count or vectors[index] is not None:
            raise SemanticUnavailable("The embedding API returned invalid batch indexes.")
        if (not isinstance(vector, list) or len(vector) != DIMENSIONS
                or any(type(v) not in (float, int) for v in vector)):
            raise SemanticUnavailable("The embedding API returned an invalid vector.")
        norm = math.hypot(*vector)
        if not math.isfinite(norm) or norm == 0:
            raise SemanticUnavailable("The embedding API returned an invalid vector.")
        vectors[index] = vector
    return vectors


class HostedEmbedder:
    """One shadow job's encoder and counters. No network access during construction."""

    identity = f"openai:{MODEL}:{DIMENSIONS}:v1"

    def __init__(self):
        self._key = _read_key()
        self.last_failure = None
        self._calls = 0
        self._failed_calls = 0
        self._priced_calls = 0
        self._input_tokens = 0

    def usage(self):
        """Cost covers only calls with a reported input token count for this model."""
        return {"calls": self._calls, "failed_calls": self._failed_calls,
                "unknown_cost_calls": self._calls - self._priced_calls, "input_tokens": self._input_tokens,
                "estimated_cost_usd": float(self._input_tokens * USD_PER_MILLION / 1_000_000),
                "usd_per_million_input_tokens": float(USD_PER_MILLION)}

    def encode(self, texts):
        self.last_failure = None
        stream = iter(texts)
        vectors = []
        while batch := list(islice(stream, 16)):
            if any(not isinstance(text, str) or not text for text in batch):
                self.last_failure = "invalid_input"
                raise SemanticUnavailable("The embedding API needs nonempty text inputs.")
            body = json.dumps({"model": MODEL, "input": batch, "encoding_format": "float"}).encode("ascii")
            self._calls += 1
            try:
                reply = _request(self._key, body)
                if not isinstance(reply, dict) or reply.get("model") != MODEL:
                    raise SemanticUnavailable("The embedding API returned an unexpected model.")
                usage = reply.get("usage")
                tokens = usage.get("prompt_tokens") if isinstance(usage, dict) else None
                if type(tokens) is int and 0 <= tokens <= len(batch) * 8192:
                    self._input_tokens += tokens
                    self._priced_calls += 1
                vectors.extend(_ordered_vectors(reply.get("data"), len(batch)))
            except _HTTPRejection as error:
                self.last_failure = error.code
                self._failed_calls += 1
                raise
            except (OSError, http.client.HTTPException):
                self.last_failure = "network"
                self._failed_calls += 1
                raise SemanticUnavailable("Could not reach the embedding API or finish reading its response.") from None
            except SemanticUnavailable:
                self.last_failure = "invalid_response"
                self._failed_calls += 1
                raise
            except (ValueError, OverflowError, RecursionError):
                self.last_failure = "invalid_response"
                self._failed_calls += 1
                raise SemanticUnavailable("Could not read a complete embedding API response.") from None
        return vectors
