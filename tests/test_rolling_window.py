import unittest

from lantern.rolling_window import RollingCapacityError, RollingWindowError, group_turn, select_window


def message_group(key, cost, turn=None):
    item = {"role": "user", "content": key}
    return group_turn(turn or key, [(key, item, cost)])[0]


def select(units, limit, mode="max_fit", **kwargs):
    return select_window(units, mode=mode, window_tokens=limit + 15,
                         output_reserve=10, pinned_tokens=5, **kwargs)


class RollingWindowTests(unittest.TestCase):
    def test_max_fit_uses_event_boundaries_and_never_skips_a_large_older_event(self):
        groups = [message_group("1", 1, "t1"), message_group("2", 6, "t1"),
                  message_group("3", 2, "t1"), message_group("4", 1, "t2")]
        selected = select(groups, 4)
        self.assertEqual(selected.units, tuple(groups[2:]))
        self.assertEqual(selected.history_tokens, 3)
        self.assertEqual(selected.oldest_key, "3")
        self.assertIsNone(selected.evicted_items)
        self.assertIsNone(selected.evicted_units)
        self.assertEqual(select(groups, 9).units, tuple(groups[1:]))
        self.assertEqual(select(groups, 4, "batched").units, tuple(groups[3:]))

    def test_pairs_interleaved_parallel_calls_without_rewriting_or_reordering(self):
        items = [
            {"role": "user", "content": "original"},
            {"type": "function_call", "call_id": "a", "arguments": " { } "},
            {"type": "function_call", "call_id": "b", "arguments": '{"x":1}'},
            {"type": "function_call_output", "call_id": "b", "output": "second first"},
            {"role": "user", "content": "steered into this turn"},
            {"type": "function_call_output", "call_id": "a", "output": "first last"},
            {"role": "assistant", "content": "done"},
        ]
        groups = group_turn("t1", [(str(i), item, 1) for i, item in enumerate(items)])
        self.assertEqual([unit.key for unit in groups], ["0", "1", "6"])
        self.assertEqual([unit.tokens for unit in groups], [1, 5, 1])
        self.assertEqual(groups[1].items, tuple(items[1:6]))
        self.assertIs(groups[1].items[0], items[1])
        self.assertEqual(select(groups, 5).units, (groups[2],))
        self.assertEqual(select(groups, 6).units, groups[1:])
        counted = select(groups, 1, previous_oldest=groups[0].key)
        self.assertEqual((counted.evicted_units, counted.evicted_items), (2, 6))

    def test_malformed_tool_exchanges_require_an_explicit_error(self):
        call = {"type": "function_call", "call_id": "a"}
        result = {"type": "function_call_output", "call_id": "a"}
        for items in ([call], [result], [call, call, result], [call, result, result],
                      [{"type": "function_call", "call_id": ""}]):
            with self.subTest(items=items), self.assertRaises(RollingWindowError):
                group_turn("t1", [(str(i), item, 1) for i, item in enumerate(items)])

    def test_batched_advances_by_whole_turns_only_under_pressure(self):
        groups = [message_group("a1", 2, "a"), message_group("a2", 2, "a"),
                  message_group("b", 3), message_group("c", 2), message_group("d", 1)]
        first = select(groups[:4], 9, "batched", batch_size=2)
        restart = select(groups[:4], 9, "batched", batch_size=2, previous_oldest=first.oldest_key)
        self.assertEqual(first.units, restart.units)
        self.assertEqual(restart.evicted_items, 0)
        shifted = select(groups, 9, "batched", batch_size=2, previous_oldest=restart.oldest_key)
        self.assertEqual(shifted.oldest_key, "c")
        self.assertEqual(shifted.evicted_items, 3)
        self.assertEqual(shifted.history_tokens, 3)
        # Even if the budget expands, the batched opening remains stable.
        same = select(groups, 50, "batched", batch_size=2, previous_oldest=shifted.oldest_key)
        self.assertEqual(same.units, shifted.units)
        self.assertEqual(same.evicted_items, 0)
        self.assertEqual(select(groups, 50, previous_oldest=shifted.oldest_key).units, tuple(groups))

    def test_large_event_can_force_multiple_batches_and_current_turn_is_preserved(self):
        groups = [message_group(str(i), 1) for i in range(9)]
        groups += [message_group("big", 7, "running"), message_group("steer", 1, "running")]
        selected = select(groups, 10, "batched", batch_size=3, previous_oldest="0")
        self.assertEqual(selected.units, tuple(groups[-2:]))
        self.assertEqual(selected.evicted_units, 9)
        self.assertEqual(selected.evicted_items, 9)
        # The last turn cannot be evicted to complete a nominal batch.
        self.assertEqual(select(groups, 9, "batched", batch_size=30, previous_oldest="0").units,
                         tuple(groups[-2:]))

    def test_refill_starts_mid_turn_then_keeps_that_opening_until_a_four_turn_scroll(self):
        groups = [message_group("a/1", 20, "a"), message_group("a/2", 2, "a")]
        groups.extend(message_group(k, 2) for k in "bcdefgh")
        options = {"mode": "batched", "batch_size": 4}
        refilled = select(groups[:-2], 15, previous_oldest="e", refill=True, **options)
        self.assertEqual(refilled.units, select(groups[:-2], 15).units)
        self.assertEqual(refilled.oldest_key, "a/2")
        self.assertEqual(refilled.evicted_items, 0)

        extended = select(groups[:-1], 15, previous_oldest=refilled.oldest_key, **options)
        self.assertEqual(extended.units, (*refilled.units, groups[-2]))
        scrolled = select(groups, 15, previous_oldest=extended.oldest_key, **options)
        self.assertEqual(scrolled.oldest_key, "e")
        self.assertEqual(scrolled.evicted_items, 4)  # partial a, then b, c and d

    def test_refill_preserves_required_turn_and_rejects_other_policies(self):
        same_turn = [message_group("prompt", 6, "running"), message_group("reply", 6, "running")]
        with self.assertRaisesRegex(RollingCapacityError, "required history"):
            select(same_turn, 10, "batched", refill=True)
        with self.assertRaisesRegex(RollingWindowError, "batched"):
            select(same_turn, 12, "max_fit", refill=True)

    def test_equal_turns_keep_an_append_only_prefix_on_k_minus_one_requests(self):
        groups = [message_group(str(i), 10) for i in range(16)]
        current = select(groups[:4], 40, "batched", batch_size=3)
        moved = []
        for n in range(5, 17):
            following = select(groups[:n], 40, "batched", batch_size=3,
                               previous_oldest=current.oldest_key)
            moved.append(following.oldest_key != current.oldest_key)
            if not moved[-1]:
                self.assertEqual(following.units[:-1], current.units)
            current = following
        self.assertEqual(moved, [True, False, False] * 4)

    def test_output_and_harness_reserves_and_required_group_overflow(self):
        groups = [message_group("earlier", 20), message_group("now", 10)]
        with self.assertRaisesRegex(RollingCapacityError, "estimated at 10 tokens.*9 are available.*32,768 reserved"):
            select_window(groups, mode="max_fit", window_tokens=32_782, output_reserve=32_768,
                          pinned_tokens=5)
        with self.assertRaisesRegex(RollingCapacityError, "estimated at 30 tokens.*29 are available"):
            select(groups, 29, required_key="earlier")
        with self.assertRaisesRegex(RollingWindowError, "absent"):
            select(groups, 30, previous_oldest="unknown")
        with self.assertRaisesRegex(RollingWindowError, "absent"):
            select(groups, 30, required_key="unknown")
        current = [message_group("prompt", 6, "running"), message_group("tool", 6, "running")]
        self.assertEqual(select(current, 10).units, tuple(current[-1:]))
        with self.assertRaisesRegex(RollingCapacityError, "estimated at 12 tokens.*10 are available"):
            select(current, 10, "batched")

    def test_invalid_policies_keys_and_batched_cursors(self):
        a, b = message_group("a", 1, "t1"), message_group("b", 1, "t1")
        with self.assertRaisesRegex(RollingWindowError, "unique"):
            select([a, a], 5)
        with self.assertRaisesRegex(RollingWindowError, "contiguous"):
            select([a, message_group("c", 1), b], 5)
        with self.assertRaisesRegex(RollingWindowError, "first group"):
            select([a, b], 5, "batched", previous_oldest="b")
        with self.assertRaises(RollingWindowError):
            select([], 10)
        with self.assertRaises(RollingWindowError):
            select([a], 10, mode="unknown")
        with self.assertRaises(RollingWindowError):
            select([a], 10, "batched", batch_size=0)
