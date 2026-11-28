"""Offline sentence embeddings and cosine retrieval for a small curated history."""

from contextlib import closing
from functools import lru_cache
import hashlib
from itertools import islice
import math
import os
from pathlib import Path
import sqlite3
import struct


class SemanticUnavailable(ValueError):
    """The local semantic index or its optional encoder could not be used."""


_BATCH = 16
_EXCERPT = 220
_SETTING = "LANTERN_HISTORY_EMBEDDING_MODEL"


class _MiniLM:
    """The single-file all-MiniLM-L6-v2 ONNX encoder and matching WordPiece tokenizer."""

    def __init__(self, model_data, tokenizer_data, fingerprint):
        from importlib.metadata import version
        import numpy
        import onnxruntime as ort
        from tokenizers import Tokenizer

        ort.disable_telemetry_events()
        options = ort.SessionOptions()
        options.intra_op_num_threads = 1
        self.session = ort.InferenceSession(model_data, options, providers=["CPUExecutionProvider"])
        self.inputs = {item.name for item in self.session.get_inputs()}
        if self.inputs != {"input_ids", "attention_mask", "token_type_ids"}:
            raise SemanticUnavailable("The local ONNX export needs MiniLM input IDs, attention mask and token types.")
        if "last_hidden_state" not in [item.name for item in self.session.get_outputs()]:
            raise SemanticUnavailable("The local MiniLM ONNX export must supply last_hidden_state.")
        self.np = numpy
        self.tokenizer = Tokenizer.from_buffer(tokenizer_data)
        self.tokenizer.no_padding()
        self.tokenizer.enable_truncation(max_length=256, stride=0)
        self.identity = (f"minilm-mean-v1:{ort.__version__}:{version('tokenizers')}:"
                         f"{fingerprint[0]}:{fingerprint[1]}")

    def encode(self, texts):
        np = self.np
        windows = []
        for owner, encoding in enumerate(self.tokenizer.encode_batch(texts)):
            # MiniLM accepts 256 tokens. Include every overflow window rather than
            # dropping facts toward the end of a long receipt or technical identifier.
            for window in [encoding, *encoding.overflowing]:
                windows.append((owner, window.ids))
        sums = [None] * len(texts)
        for start in range(0, len(windows), _BATCH):
            batch = windows[start:start + _BATCH]
            width = max(len(ids) for _, ids in batch)
            ids = np.zeros((len(batch), width), dtype=np.int64)
            mask = np.zeros_like(ids)
            for n, (_, tokens) in enumerate(batch):
                ids[n, :len(tokens)] = tokens
                mask[n, :len(tokens)] = 1
            hidden, = self.session.run(["last_hidden_state"], {
                "input_ids": ids, "attention_mask": mask, "token_type_ids": np.zeros_like(ids)})
            for n, (owner, tokens) in enumerate(batch):
                subtotal = hidden[n, :len(tokens)].sum(axis=0, dtype=np.float64)
                sums[owner] = subtotal if sums[owner] is None else sums[owner] + subtotal
        # The caller L2-normalizes. Token sum and token mean have the same direction.
        return sums


@lru_cache(maxsize=1)
def _load_model(directory, fingerprint):
    data = [(directory / name).read_bytes() for name in ("model.onnx", "tokenizer.json")]
    if tuple(hashlib.sha256(raw).hexdigest() for raw in data) != fingerprint:
        raise SemanticUnavailable("The local embedding model changed while loading. Retry.")
    return _MiniLM(*data, fingerprint)


def _local_model():
    directory = Path(os.environ.get(_SETTING, ""))
    if not directory.is_absolute():
        raise SemanticUnavailable(f"Set {_SETTING} to an absolute local MiniLM model directory to use semantic search.")
    try:
        fingerprint = []
        for name in ("model.onnx", "tokenizer.json"):
            with (directory / name).open("rb") as file:
                fingerprint.append(hashlib.file_digest(file, "sha256").hexdigest())
        return _load_model(directory, tuple(fingerprint))
    except SemanticUnavailable:
        raise
    except ImportError as exc:
        raise SemanticUnavailable("Local semantic search requires onnxruntime, numpy and tokenizers in the worker.") from exc
    except OSError as exc:
        raise SemanticUnavailable("Cannot read the local MiniLM model.onnx and tokenizer.json files.") from exc
    except Exception as exc:
        raise SemanticUnavailable("Could not load the local MiniLM model. Check the model and tokenizer export.") from exc


def _encode(encoder, texts, dimensions=None):
    try:
        vectors = []
        for raw in encoder.encode(texts):
            values = tuple(float(v) for v in raw)
            length = math.hypot(*values)
            if (not values or len(values) > 8192 or (dimensions is not None and len(values) != dimensions)
                    or not math.isfinite(length) or not length):
                raise ValueError("Invalid vector")
            vectors.append(tuple(v / length for v in values))
        if len(vectors) != len(texts):
            raise ValueError("Incomplete batch")
        return vectors
    except SemanticUnavailable:
        raise
    except Exception as exc:
        raise SemanticUnavailable("The local encoder could not produce complete finite vectors. Check the model.") from exc


def search_passages(directory, thread, query, passages, limit=8, *, embedder=None, comparison_keys=None):
    """Rank only the supplied eligible original spans. Cache vectors, never source text or queries."""
    if type(limit) is not int or not 1 <= limit <= 20:
        raise ValueError("Use a semantic result limit from 1 to 20.")
    encoder = embedder
    if encoder is None:
        socket_path = os.environ.get("LANTERN_HISTORY_EMBEDDING_SOCKET")
        if socket_path:
            from .history_encoder_client import SocketEncoder
            encoder = SocketEncoder(socket_path)
        else:
            encoder = _local_model()
    target, = _encode(encoder, [query])
    packed = struct.Struct(f"<{len(target)}f")
    key = (thread, encoder.identity)
    directory = Path(directory)
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    stream = iter(passages)
    best = []
    comparison_best = []
    scanned = encoded = 0
    with closing(sqlite3.connect(directory / "vectors-v1.sqlite", timeout=10)) as db:
        db.execute("""CREATE TABLE IF NOT EXISTS vectors(
            thread TEXT, model TEXT, digest BLOB, vector BLOB NOT NULL,
            PRIMARY KEY(thread,model,digest)) WITHOUT ROWID""")
        while batch := list(islice(stream, _BATCH)):
            scanned += len(batch)
            # Distinguish identical diagnostics from different tools using the recorded
            # tool name. Offsets and quoted text always refer to the original passage.
            inputs = [f"{p['tool']}\n{p['text']}" if p.get("tool") else p["text"] for p in batch]
            digests = [hashlib.sha256(text.encode("utf-8")).digest() for text in inputs]
            texts = dict(zip(digests, inputs))
            slots = ",".join("?" for _ in texts)
            existing = dict(db.execute(f"""SELECT digest,vector FROM vectors
                WHERE thread=? AND model=? AND digest IN ({slots})""", (*key, *texts)))
            missing = [d for d in texts if d not in existing or len(existing[d]) != packed.size]
            if missing:
                fresh = _encode(encoder, [texts[d] for d in missing], len(target))
                for digest, values in zip(missing, fresh):
                    existing[digest] = packed.pack(*values)
                with db:
                    db.executemany("INSERT OR REPLACE INTO vectors VALUES(?,?,?,?)",
                                   ((*key, d, existing[d]) for d in missing))
                encoded += len(missing)
            for passage, digest in zip(batch, digests):
                values = packed.unpack(existing[digest])
                score = math.fsum(q * v for q, v in zip(target, values))
                if not math.isfinite(score):
                    raise SemanticUnavailable("The local vector cache contains an invalid vector. Rebuild that cache.")
                match = {k: passage[k] for k in ("ref", "offset", "at", "source", "author", "tool", "turn",
                                                 "recorded_at", "provenance")
                         if passage.get(k) is not None}
                if passage.get("source") == "file_grant":
                    for field in ("grant_id", "filenames", "mode", "decided_at", "revoked_at", "status", "receipt_ref"):
                        if field in passage:
                            match[field] = passage[field]
                match.update(length=len(passage["text"]), excerpt=passage["text"][:_EXCERPT],
                             score=max(-1.0, min(1.0, score)))
                best.append(match)
                if comparison_keys is not None and (match["ref"], match["offset"]) in comparison_keys:
                    comparison_best.append(match)
            best.sort(key=lambda m: (-m["score"], m["ref"], m["offset"]))
            del best[limit:]
            if comparison_keys is not None:
                comparison_best.sort(key=lambda m: (-m["score"], m["ref"], m["offset"]))
                del comparison_best[limit:]
    result = {"matches": best, "semantic": {"model": encoder.identity, "candidate_passages": scanned,
                                            "new_vectors": encoded, "reused_passages": scanned - encoded}}
    if comparison_keys is not None:
        result["comparison_matches"] = comparison_best
    return result
