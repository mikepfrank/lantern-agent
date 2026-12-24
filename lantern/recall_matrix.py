"""Resident float32 embeddings for exact, per-report automatic recall."""

from array import array
from heapq import nlargest
import math

from . import recall_large
from .history_vectors import SemanticUnavailable
from .recall_large import DIMENSIONS, LIMIT


# A float32 dot of 3,072 unit-vector components has absolute roundoff
# bounded by gamma(2d) * ||x|| * ||y||, under 0.0004 even for sequential
# multiply and add. Allow both the candidate and the cutoff to move.
_ERROR = .0004


class Matrix:
    """One packed row per unique, already validated passage vector.

    Callers serialize updates and queries. Only eligible report rows passed
    to rank may compete, regardless of which other vectors are resident.
    """

    def __init__(self):
        try:
            import numpy
        except ImportError:
            numpy = None
        self._np = numpy
        self.backend = "numpy" if numpy is not None else "scalar"
        self._data = array("f")
        self._texts = []
        self._slots = {}

    def __len__(self):
        return len(self._texts)

    def __contains__(self, text):
        return text in self._slots

    def get(self, text):
        slot = self._slots.get(text)
        if slot is not None:
            start = slot * DIMENSIONS
            return self._data[start:start + DIMENSIONS]

    def update(self, vectors):
        """Append only missing rows. The array grows in amortized blocks."""
        for text, vector in vectors.items():
            if text in self._slots:
                continue
            if len(vector) != DIMENSIONS:
                raise SemanticUnavailable("Mismatched embedding dimensions.")
            self._data.extend(vector)
            self._slots[text] = len(self._texts)
            self._texts.append(text)

    def retain(self, texts):
        """Fill each discarded slot with the last row to avoid shifting the rest."""
        for text in self._slots.keys() - set(texts):
            slot = self._slots.pop(text)
            last = self._texts.pop()
            if text != last:
                start = slot * DIMENSIONS
                self._data[start:start + DIMENSIONS] = self._data[-DIMENSIONS:]
                self._slots[last] = slot
                self._texts[slot] = last
            del self._data[-DIMENSIONS:]

    def _scores(self, target):
        np = self._np
        matrix = np.frombuffer(self._data, dtype=np.float32).reshape(-1, DIMENSIONS)
        return (matrix @ np.frombuffer(target, dtype=np.float32)).tolist()

    def rank(self, rows, target, limit=LIMIT):
        """Screen in float32, then use the original scorer for every possible winner."""
        if (self._np is None or type(limit) is not int or not 1 <= limit <= LIMIT
                or len(self) <= limit or not isinstance(target, array) or target.typecode != "f"
                or len(target) != DIMENSIONS or not math.isclose(math.hypot(*target), 1., abs_tol=1e-5)):
            return recall_large.rank(rows, self, target, limit)

        scores = self._scores(target)
        best = {}
        candidates = []
        for row in rows:
            slot = self._slots.get(row["text"])
            if slot is None:
                continue
            score = scores[slot]
            if not math.isfinite(score):
                raise SemanticUnavailable("Invalid embedding similarity.")
            candidates.append((score, row))
            ref = row["ref"]
            if ref not in best or score > best[ref]:
                best[ref] = score
        if not best:
            return []

        # A report may contribute many passages. Establish the threshold
        # across distinct reports, then reconsider all passages near it,
        # including ties within a report. Recheck near -1 for range errors.
        cutoff = nlargest(limit, best.values())[-1] - 2 * _ERROR
        finalists = (row for score, row in candidates if score >= cutoff or score <= -1. + _ERROR)
        return recall_large.rank(finalists, self, target, limit)
