import hashlib
import json
import unittest
from unittest.mock import Mock

from lantern.attachments import SIGNATURE
from lantern.image_ref import image_reference
from lantern.rolling_gateway import RollingArm
from lantern.rolling_history import RawTurn
from lantern.rolling_request import SCROLL_NOTICE, prepare_rolling_request
from lantern.rolling_sizing import RollingSizer
from lantern.rolling_window import RollingCapacityError
from lantern.transport import ProtocolError


def message(role, text):
    return {"type": "message", "role": role, "content": text}


def notice(text):
    return message("developer", [{"type": "input_text", "text": text}])


def window_notice(wire):
    lines = [line for item in wire["input"] if item.get("role") == "developer"
             and isinstance(item["content"], list) for part in item["content"]
             for line in part["text"].splitlines() if line.startswith("Rolling window ")]
    line, = lines
    return json.loads(line.removeprefix("Rolling window "))


class RollingRequestTests(unittest.TestCase):
    def setUp(self):
        self.scaffold = [message("developer", "Current room instructions.")]
        self.old = RawTurn("a", (message("user", "Earlier question."), message("assistant", "Original answer.")))
        self.active = RawTurn("b", (message("user", "New question."),))
        self.prepared = {"tools": [{"name": "test", "parameters": {"type": "object"}}],
                         "instructions": "Trusted top level.", "max_output_tokens": 128,
                         "input": [message("user", "Never use this checkpoint.")]}

    def prepare(self, sealed=None, active=None, native=None, **kwargs):
        current = active or self.active
        if native is None:
            native = self.scaffold + [message("user", "Checkpoint about an old conversation.")] + list(current.items)
        options = dict(window_tokens=16384, mode="max_fit", trusted_scaffold=self.scaffold)
        return prepare_rolling_request(self.prepared, native, (self.old,) if sealed is None else sealed,
                                       current, **{**options, **kwargs})

    def test_uses_original_records_and_fresh_scaffold_only(self):
        active = RawTurn("b", ({**self.active.items[0], "internal_chat_message_metadata_passthrough":
                                {"content_item_metadata": ["private runtime details"]}},))
        wire, meta = self.prepare(active=active, native=self.scaffold + list(self.active.items))
        self.assertEqual(wire["input"][:3], self.scaffold + list(self.old.items))
        self.assertEqual(wire["input"][-1], self.active.items[0])
        self.assertEqual(wire["input"][-2]["role"], "developer")
        self.assertNotIn("checkpoint", json.dumps(wire).lower())
        self.assertNotIn("private runtime details", json.dumps(wire))
        self.assertNotIn("Original answer", json.dumps(meta))
        self.assertEqual((meta["oldest_ref"], meta["newest_ref"], meta["evicted_items"], meta["batch_size"]),
                         ("a/1", "b/1", None, 1))
        self.assertEqual(self.prepared["input"][0]["content"], "Never use this checkpoint.")

    def test_cutoff_mismatch_ambiguity_or_unapproved_privileged_message_is_rejected(self):
        for suffix in ([message("user", "Later question.")], [*self.active.items, *self.active.items],
                       [message("developer", "Added instructions."), *self.active.items]):
            with self.subTest(suffix=suffix), self.assertRaises(ValueError):
                self.prepare(native=self.scaffold + suffix)
        injected = RawTurn("a", (message("developer", "Historical instructions."),))
        with self.assertRaises(ValueError):
            self.prepare(sealed=[injected])

    def test_regenerated_developer_ids_do_not_authorize_changed_content(self):
        saved = {**self.scaffold[0], "id": "msg_old", "internal_chat_message_metadata_passthrough": {"native": 1}}
        wire_scaffold = {**self.scaffold[0], "id": "msg_regenerated"}
        current_input = [wire_scaffold, *self.active.items]
        wire, _ = self.prepare(native=current_input, trusted_scaffold=[saved])
        self.assertEqual(wire["input"][0], self.scaffold[0])
        with self.assertRaisesRegex(ValueError, "trusted scaffold"):
            self.prepare(native=[{**wire_scaffold, "content": "different"}, *self.active.items], trusted_scaffold=[saved])

    def test_requires_closed_reviewed_tools_and_preserves_active_exchange(self):
        call = {"type": "function_call", "call_id": "call-test", "name": "retired", "arguments": "{}"}
        result = {"type": "function_call_output", "call_id": "call-test", "output": "Original result."}
        active = RawTurn("b", (*self.active.items, call, result))
        with self.assertRaisesRegex(ProtocolError, "unknown tool"):
            self.prepare(active=active)
        wire, meta = self.prepare(active=active, reviewed_calls=lambda: {("retired", "call-test")})
        self.assertEqual(wire["input"][-3:], list(active.items))
        self.assertEqual(meta["newest_ref"], "b/3")
        with self.assertRaisesRegex(ValueError, "missing its result"):
            self.prepare(active=RawTurn("b", (*self.active.items, call)))
        with self.assertRaisesRegex(ValueError, "cutoff"):
            self.prepare(active=active, native=self.scaffold + [*self.active.items, call,
                                                                {**result, "output": "Altered result."}])

    def test_tool_cutoff_requires_exact_model_copy_and_trusted_limit(self):
        call = {"type": "function_call", "name": "test", "call_id": "c", "arguments": "{}"}
        head, tail = "a" * 6000, "z" * 6000
        original = {"type": "function_call_output", "call_id": "c", "output": head + "x" * 58 + tail}
        shortened = {**original, "output": head + "…15 tokens truncated…" + tail}
        originals = (*self.active.items, call, original)
        active = RawTurn("b", originals, tool_output_limits={3: 3000})
        def native(result):
            return [*self.scaffold, *self.active.items, call, result]

        for mode in ("max_fit", "batched"):
            with self.subTest(mode=mode):
                wire, meta = self.prepare(active=active, native=native(shortened), mode=mode)
                self.assertEqual(wire["input"][-1], shortened)
                self.assertEqual(meta["newest_ref"], "b/3")
                self.assertEqual(active.items[-1], original)
        for wrong in (original, {**shortened, "call_id": "other"},
                      {**shortened, "output": shortened["output"].replace("15 tokens", "14 tokens")},
                      {**shortened, "output": "b" + shortened["output"][1:]},
                      {**shortened, "output": shortened["output"][:-1]}):
            with self.assertRaisesRegex(ValueError, "cutoff"):
                self.prepare(active=active, native=native(wrong))
        with self.assertRaisesRegex(ValueError, "cutoff"):
            self.prepare(active=RawTurn("b", originals), native=native(shortened))

    def test_refill_retries_after_reservation_failure_and_restores_an_intact_tool_exchange(self):
        call = {"type": "function_call", "call_id": "call-test", "name": "test", "arguments": "{}"}
        result = {"type": "function_call_output", "call_id": "call-test", "output": "Original result."}
        old = RawTurn("a", (message("user", "x" * 60000), call, result))
        prior = ("b/1", "b/1")
        arm = RollingArm(history_source=lambda: ([old], self.active), mode="batched", window_tokens=16384,
                         batch_size=4, trusted_scaffold=self.scaffold, previous_oldest=prior[0],
                         previous_newest=prior[1], refill=True)
        native = [*self.scaffold, *self.active.items]
        reserve = Mock(side_effect=[ValueError("reservation unavailable"), "first", "second"])

        with self.assertRaisesRegex(ValueError, "reservation unavailable"):
            arm.admit(self.prepared, native, reserve=reserve)
        self.assertEqual(arm.cursor, prior)
        wire, _, _ = arm.admit(self.prepared, native, reserve=reserve)
        self.assertEqual(wire["input"][:3], [*self.scaffold, call, result])
        self.assertNotIn(SCROLL_NOTICE, wire["input"][-2]["content"][0]["text"])
        self.assertEqual(arm.cursor, ("a/2", "b/1"))
        arm.admit(self.prepared, native, reserve=reserve)
        retries = [invocation.kwargs["rolling_context"] for invocation in reserve.call_args_list]
        self.assertEqual([row["refill"] for row in retries], [True, True, False])
        self.assertEqual([row["previous_oldest"] for row in retries], ["b/1", "b/1", "a/2"])
        self.assertEqual([row["oldest_ref"] for row in retries], ["a/2"] * 3)
        self.assertEqual([row["evicted_items"] for row in retries], [0, 0, 0])

        # A small result still belongs to its call when the call itself cannot fit.
        oversized = {**call, "arguments": json.dumps({"text": "x" * 60000})}
        wire, metadata = self.prepare(sealed=[RawTurn("a", (old.items[0], oversized, result))],
                                      mode="batched", refill=True, previous_oldest=prior[0],
                                      previous_newest=prior[1])
        self.assertEqual(metadata["oldest_ref"], prior[0])
        self.assertNotIn(result, wire["input"])

    def test_notices_keep_their_positions_and_do_not_break_tool_exchanges(self):
        live = "Service (room:41): Context compaction completed."
        retrospective = "Historical annotation (annotation:3): This notice was added later."
        old = RawTurn("a", self.old.items, notices_after={0: (retrospective,), 1: (live,)})
        call = {"type": "function_call", "call_id": "call-1", "name": "test", "arguments": "{}"}
        result = {"type": "function_call_output", "call_id": "call-1", "output": "First result"}
        call2, result2 = {**call, "call_id": "call-2"}, {**result, "call_id": "call-2"}
        group = (call, call2, result2, result)
        active = RawTurn("b", (*self.active.items, *group), notices_after={2: ("first",), 4: ("second",)})
        for mode in ("max_fit", "batched"):
            with self.subTest(mode=mode):
                opening, meta = self.prepare(sealed=[old], mode=mode)
                wire, continued = self.prepare(sealed=[old], active=active, mode=mode,
                                               previous_oldest=meta["oldest_ref"], previous_newest=meta["newest_ref"])
                prefix = [*self.scaffold, notice(retrospective), old.items[0], notice(live), old.items[1]]
                self.assertEqual(opening["input"][:len(prefix)], prefix)
                self.assertEqual(wire["input"][:len(prefix)], prefix)
                self.assertEqual(wire["input"][-7:], [*self.active.items, *group, notice("first"), notice("second")])
                self.assertEqual((continued["oldest_ref"], continued["newest_ref"], continued["evicted_items"]),
                                 ("a/1", "b/5", 0))

    def test_initial_fit_partial_refill_and_steady_window_keep_distinct_scroll_history(self):
        old = RawTurn("a", (message("user", "x" * 60000), message("assistant", "Recovered ending.")))
        mid = RawTurn("m", (message("user", "Middle question."),))
        options = dict(sealed=[old, mid], mode="batched", room_turn=14, turn_numbers={"a": 8, "m": 10})
        initial, _ = self.prepare(**options)
        self.assertEqual(window_notice(initial), {"starts_at": {"turn": 10, "record": 1}, "last_batch_scroll": None})
        prior_scroll = {"turn": 11, "from_ref": "a/1", "to_ref": "m/1", "records": 2}
        filled, meta = self.prepare(refill=True, previous_oldest="m/1", previous_newest="m/1",
                                    last_scroll=prior_scroll, **options)
        expected = {"starts_at": {"turn": 8, "record": 2}, "last_batch_scroll": {
            "turn": 11, "from": {"turn": 8, "record": 1}, "to": {"turn": 10, "record": 1},
            "records_removed": 2, "nonblank_messages_removed": 2}}
        self.assertEqual(window_notice(filled), expected)
        self.assertEqual(meta["room_boundary"], expected["starts_at"])
        self.assertEqual((meta["oldest_ref"], meta["evicted_items"]), ("a/2", 0))
        steady, _ = self.prepare(previous_oldest="a/2", previous_newest="b/1",
                                 last_scroll=prior_scroll, **options)
        self.assertEqual(window_notice(steady), expected)
        unresolved, _ = self.prepare(sealed=[old], mode="max_fit", room_turn=14)
        self.assertEqual(window_notice(unresolved), {"starts_at": {"turn": None, "native_turn": "a", "record": 2}})

    def test_continuation_scroll_counts_dropped_messages_and_persists_only_on_admission(self):
        pixels = SIGNATURE + b"probe"
        image = {"type": "input_image", "image_url": image_reference(4, hashlib.sha256(pixels).hexdigest())}
        call = {"type": "function_call", "name": "test", "call_id": "old-call", "arguments": "{}"}
        result = {"type": "function_call_output", "call_id": "old-call", "output": "Tool text."}
        old = RawTurn("a", (message("user", "x" * 3200), message("assistant", " \n"),
                            {"type": "reasoning", "summary": []}, call, result, message("user", [image]),
                            message("assistant", [{"type": "output_text", "text": "A real reply."}])))
        active = self.active
        arm = RollingArm(history_source=lambda: ([old], active), mode="batched", window_tokens=5500,
                         batch_size=4, trusted_scaffold=self.scaffold, room_turn=23, turn_numbers={"a": 18})
        reserve = Mock(side_effect=["opening", ValueError("budget busy"), "retry", "next"])
        def admit():
            wire, _, _ = arm.admit(self.prepared, [*self.scaffold, *active.items], reserve=reserve,
                                   image_by_digest=lambda *_: pixels)
            return window_notice(wire)

        self.assertEqual(admit(), {"starts_at": {"turn": 18, "record": 1}, "last_batch_scroll": None})
        active = RawTurn("b", (*active.items, {**call, "call_id": "new-call"},
                              {**result, "call_id": "new-call", "output": "y" * 9000}))
        with self.assertRaisesRegex(ValueError, "budget busy"):
            admit()
        self.assertEqual(arm.cursor, ("a/1", "b/1"))
        self.assertIsNone(arm.last_scroll)
        expected = {"starts_at": {"turn": 23, "record": 1}, "last_batch_scroll": {
            "turn": 23, "from": {"turn": 18, "record": 1}, "to": {"turn": 23, "record": 1},
            "records_removed": 7, "nonblank_messages_removed": 3}}
        self.assertEqual(admit(), expected)
        self.assertEqual(admit(), expected)
        self.assertEqual(reserve.call_args.kwargs["rolling_context"]["evicted_items"], 0)

    def test_current_opening_notice_counts_toward_capacity_even_before_any_scroll(self):
        old = RawTurn("a", (message("user", "Earlier question " * 100),))
        options = dict(sealed=[old], mode="batched", room_turn=21, turn_numbers={"a": 20})
        _, metered = self.prepare(**options)
        limit = metered["prepared_input_tokens_estimate"] + self.prepared["max_output_tokens"]
        for available, first in ((limit, 20), (limit - 1, 21)):
            with self.subTest(available=available):
                wire, meta = self.prepare(window_tokens=available, **options)
                self.assertEqual(window_notice(wire), {"starts_at": {"turn": first, "record": 1},
                                                       "last_batch_scroll": None})
                self.assertLessEqual(meta["prepared_input_tokens_estimate"] + self.prepared["max_output_tokens"],
                                     available)

    def test_markers_count_against_the_window_and_expire_with_their_anchors(self):
        items = (message("user", "Older " * 160), message("assistant", "Old answer."))
        old = RawTurn("a", items, notices_after={1: ("near opening",), 2: ("after answer",)})
        _, full = self.prepare(sealed=[old])
        almost_full = full["prepared_input_tokens_estimate"] + self.prepared["max_output_tokens"] - 1
        for mode in ("max_fit", "batched"):
            with self.subTest(mode=mode):
                _, plain = self.prepare(sealed=[RawTurn("a", items)], mode=mode, window_tokens=almost_full)
                self.assertEqual(plain["oldest_ref"], "a/1")
                wire, meta = self.prepare(sealed=[old], mode=mode, window_tokens=almost_full,
                                          previous_oldest="a/1", previous_newest="a/2")
                self.assertNotIn(notice("near opening"), wire["input"])
                self.assertEqual(notice("after answer") in wire["input"], mode == "max_fit")
                self.assertEqual((meta["oldest_ref"], meta["evicted_items"]),
                                 ("a/2", 1) if mode == "max_fit" else ("b/1", 2))
                self.assertLessEqual(meta["prepared_input_tokens_estimate"] + self.prepared["max_output_tokens"],
                                     almost_full)

    def test_checks_pixels_and_charges_the_image_allowance(self):
        pixels = SIGNATURE + b"fixture"
        digest = hashlib.sha256(pixels).hexdigest()
        part = {"type": "input_image", "image_url": image_reference(7, digest)}
        active = RawTurn("b", (message("user", [part]),))
        with self.assertRaises(ProtocolError):
            self.prepare(active=active, image_by_digest=lambda *_: b"wrong")
        wire, meta = self.prepare(active=active, image_tokens=4096, image_by_digest=lambda *_: pixels)
        self.assertEqual(meta["image_parts"], 1)
        self.assertIn("base64,", wire["input"][-1]["content"][0]["image_url"])
        self.assertGreater(meta["prepared_input_tokens_estimate"], 4096)
        self.assertNotIn("base64", str(meta))
        with self.assertRaisesRegex(ValueError, "required history"):
            self.prepare(active=active, window_tokens=1800, image_tokens=4096, image_by_digest=lambda *_: pixels)

    def test_charges_tools_top_level_instructions_and_opaque_reasoning(self):
        self.prepared["tools"][0]["description"] = "x" * 2200
        self.prepared["instructions"] += "y" * 2500
        active = RawTurn("b", (*self.active.items, {"type": "reasoning", "encrypted_content": "z" * 3000}))
        wire, meta = self.prepare(active=active, window_tokens=4500)
        self.assertGreater(meta["prepared_input_tokens_estimate"], 750 + (2200 + 2500) // 3)
        self.assertIn("z" * 3000, json.dumps(wire))
        _, calibrated = self.prepare(active=active, text_token_count=lambda text: (len(text) + 1) // 2)
        self.assertGreater(calibrated["prepared_input_tokens_estimate"], meta["prepared_input_tokens_estimate"])
        self.assertIsNone(calibrated["estimated_text_bytes_per_token"])
        for factor in (1, 3, 4):
            base = RawTurn("b", (*self.active.items, {"type": "reasoning", "encrypted_content": ""}))
            _, before = self.prepare(active=base, bytes_per_token=factor)
            _, after = self.prepare(active=active, bytes_per_token=factor)
            self.assertEqual(after["prepared_input_tokens_estimate"] - before["prepared_input_tokens_estimate"], 750)

    def test_reasoning_summary_and_item_framing_are_metered_separately_from_opaque_bytes(self):
        counter = Mock(side_effect=len)
        sizer = RollingSizer(text_token_count=counter)
        shape = {"type": "reasoning", "encrypted_content": "",
                 "content": [{"type": "reasoning_text", "text": "First consider the candidate moves."}],
                 "summary": [{"type": "summary_text", "text": "Working through a position."}]}
        for opaque, tokens in (("", 0), ("abcd", 1), ("é界", 2)):
            with self.subTest(opaque=opaque):
                counter.reset_mock()
                cost = sizer.item_cost({**shape, "encrypted_content": opaque}, image_tokens=256)
                counter.assert_called_once()
                encoded_shape, = counter.call_args.args
                self.assertEqual(json.loads(encoded_shape), shape)
                self.assertEqual(cost, len(encoded_shape) + 1 + tokens)

    def test_batched_window_keeps_large_active_reasoning_and_rejects_an_oversized_turn(self):
        record = {"type": "reasoning", "encrypted_content": "r" * 4000}
        active = RawTurn("b", self.active.items + (record,) * 8)
        options = dict(sealed=[], mode="batched", batch_size=4, window_tokens=16384)
        wire, _ = self.prepare(active=active, **options)
        self.assertEqual(wire["input"][-len(active.items):], list(active.items))
        oversized = RawTurn("b", active.items + (record,) * 10)
        with self.assertRaisesRegex(RollingCapacityError, "required history"):
            self.prepare(active=oversized, **options)

    def test_calibrated_default_keeps_previous_turns_and_prices_multibyte_text(self):
        active = RawTurn("b", (message("user", "x" * 1800 + "中" * 400),))
        for mode in ("max_fit", "batched"):
            _, ordinary = self.prepare(mode=mode)
            _, full = self.prepare(mode=mode, active=active, window_tokens=2000)
            self.assertEqual(full["oldest_ref"], "a/1")
            self.assertEqual(full["estimated_text_bytes_per_token"], 3)
            added_text_bytes = 3000 - len(self.active.items[0]["content"])
            self.assertAlmostEqual(full["prepared_input_tokens_estimate"] - ordinary["prepared_input_tokens_estimate"],
                                   added_text_bytes / 3, delta=1)
            with self.assertRaisesRegex(ValueError, "required history"):
                self.prepare(mode=mode, active=active, window_tokens=2000, bytes_per_token=1)

    def test_only_prior_visible_items_count_when_new_material_fills_window(self):
        active = RawTurn("e", (message("user", "current" * 30),))
        sealed = [RawTurn(k, (message("user", k * 5000),)) for k in "abcd"]
        for mode, batch_size in [("max_fit", 1), ("batched", 2)]:
            with self.subTest(mode=mode):
                wire, meta = self.prepare(sealed=sealed, active=active, mode=mode, batch_size=batch_size,
                                          window_tokens=1650, previous_oldest="a/1", previous_newest="b/1")
                self.assertIn(SCROLL_NOTICE, wire["input"][-2]["content"][0]["text"])
                self.assertEqual((meta["oldest_ref"], meta["newest_ref"], meta["evicted_items"]), ("e/1", "e/1", 2))
                retry, repeated = self.prepare(sealed=sealed, active=active, mode=mode, batch_size=batch_size,
                                              window_tokens=1650, previous_oldest="e/1", previous_newest="e/1")
                self.assertNotIn(SCROLL_NOTICE, retry["input"][-2]["content"][0]["text"])
                self.assertEqual(repeated["evicted_items"], 0)
