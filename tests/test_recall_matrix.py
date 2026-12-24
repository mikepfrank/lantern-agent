from array import array
import math
import sys
import unittest
from unittest.mock import patch

from lantern import recall_large
from lantern.history_vectors import SemanticUnavailable
from lantern.recall_matrix import DIMENSIONS, Matrix


def vector(x=1.):
    return array("f", [x, math.sqrt(1. - x*x)]) + array("f", [0.]) * (DIMENSIONS - 2)


class MatrixTests(unittest.TestCase):
    def test_incremental_updates_eviction_and_reuse(self):
        m = Matrix()
        vectors = {str(i): vector(i / 100) for i in range(95)}
        m.update(vectors)
        m.update({"3": vector(-1), "last": vector()})
        self.assertEqual(len(m), 96)
        self.assertEqual(m.get("3"), vectors["3"])
        m.get("3")[0] = 0.
        self.assertEqual(m.get("3"), vectors["3"])
        m.retain(str(i) for i in range(0, 95, 3))
        self.assertNotIn("last", m)
        self.assertEqual(len(m), 32)
        m.update({"last": vector(-1)})
        self.assertEqual(m.get("last"), vector(-1))
        for i in range(95):
            self.assertEqual(m.get(str(i)), None if i % 3 else vectors[str(i)])
        m.retain([])
        self.assertEqual(len(m), 0)
        m.update(vectors)
        self.assertEqual(m.get("5"), vectors["5"])

    def check_parity(self, m):
        # More than twenty top-scoring passages come from one source.
        vectors = {str(i): vector(i / 60) for i in range(-45, 60)}
        rows = [dict(ref=str(min(i, 31)), text=str(i), offset=2) for i in range(-45, 60)]
        rows += [dict(ref="31", text="59", offset=1), dict(ref="other", text="59"),
                 dict(ref="missing", text="absent")]
        m.update(vectors)
        m.update({"not eligible": vector()})
        for x in (1., .3, -1.):
            for limit in (1, 20):
                target = vector(x)
                self.assertEqual(m.rank(reversed(rows), target, limit),
                                 recall_large.rank(reversed(rows), vectors, target, limit))
        self.assertEqual(m.rank([], vector()), [])
        m.retain(["1", "2", "3"])
        self.assertEqual(m.rank(rows, vector()), recall_large.rank(rows, m, vector()))

    def test_rank_and_exact_scores(self):
        self.check_parity(Matrix())

    def test_no_numpy_required(self):
        with patch.dict(sys.modules, {"numpy": None}):
            m = Matrix()
        self.assertEqual(m.backend, "scalar")
        self.check_parity(m)

    def test_float32_roundoff_cannot_change_cutoff_or_within_report_winner(self):
        m = Matrix()
        rows = [dict(ref="a", text="high", offset=7), dict(ref="a", text="low", offset=0),
                dict(ref="b", text="mid"), dict(ref="c", text="distant")]
        vectors = {"high": vector(.5), "low": vector(.4999999),
                   "mid": vector(.49999995), "distant": vector(0)}
        m.update(vectors)
        # Simulate a tiny reversal in the fast score ordering on any platform.
        with patch.object(m, "_np", object()), patch.object(m, "_scores", return_value=[
                .4999998, .5000001, .5000002, 0.]), patch.object(m, "get", wraps=m.get) as lookup:
            self.assertEqual(m.rank(rows, vector(), 1), recall_large.rank(rows, vectors, vector(), 1))
            self.assertEqual(lookup.call_count, 3)

    def test_invalid_limit_and_dimensions(self):
        m = Matrix()
        with self.assertRaises(SemanticUnavailable):
            m.update({"short": array("f", [1])})
        self.assertEqual(len(m), 0)
        m.update({"x": vector()})
        rows = [dict(ref="a", text="x")]
        with self.assertRaises(SemanticUnavailable):
            m.rank(rows, array("f", [1]))
        for limit in (True, 0, 21):
            with self.assertRaises(ValueError):
                m.rank(rows, vector(), limit)
