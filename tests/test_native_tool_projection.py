from copy import deepcopy
import unittest

from lantern.native_tool_projection import project_tool_result


def result(output):
    return {"type": "function_call_output", "call_id": "call-42", "output": output}


def text_part(text):
    return {"type": "input_text", "text": text}


class NativeToolProjectionTests(unittest.TestCase):
    def test_matches_the_native_three_thousand_token_cutoff(self):
        head = "h" * 5999 + "\n"
        tail = "\n" + "t" * 5999
        for middle, marker in (("", ""), ("x", "…1 tokens truncated…"),
                               ("x" * 58, "…15 tokens truncated…")):
            with self.subTest(removed=len(middle)):
                original = {**result(head + middle + tail), "id": "original-id"}
                projected = project_tool_result(original, 3000)
                self.assertEqual(projected, {**original, "output": head + marker + tail})
                self.assertEqual(original["output"], head + middle + tail)

    def test_utf8_slices_drop_partial_characters_at_both_boundaries(self):
        # 16 bytes in total. Each four-byte end slice cuts through a character.
        original = result("abc🙂\nzz\néxyz")
        self.assertEqual(project_tool_result(original, 2)["output"], "abc…2 tokens truncated…xyz")

    def test_zero_budget_and_untruncated_empty_string(self):
        self.assertEqual(project_tool_result(result("hello"), 0)["output"], "…2 tokens truncated…")
        original = result("")
        self.assertIs(project_tool_result(original, 0), original)

    def test_supported_multipart_results_share_one_budget_in_order(self):
        image = {"type": "input_image", "image_url": "lantern-page:1", "detail": "high"}
        original = result([text_part("a"), text_part(""), text_part("ABCDEFGHIJKLM"),
                           text_part("Z"), image, text_part("tail"), text_part("")])
        saved = deepcopy(original)
        expected = [text_part("a"), text_part("ABCD…2 tokens truncated…JKLM"), image,
                    text_part("[omitted 2 text items ...]")]
        self.assertEqual(project_tool_result(original, 3), result(expected))
        self.assertEqual(original, saved)
        self.assertEqual(project_tool_result(result([text_part("skip"), image, text_part("")]), 0),
                         result([image, text_part("[omitted 1 text items ...]")]))

    def test_unknown_shape_or_unrecorded_budget_preserves_exact_original(self):
        for other_part in ({"type": "output_text", "text": "x"}, {"type": "input_audio"},
                           {"type": "input_text", "text": "x", "other": True}, None):
            with self.subTest(part=other_part):
                original = result([text_part("x" * 40), other_part])
                self.assertIs(project_tool_result(original, 1), original)
        original = result("x" * 50)
        self.assertIs(project_tool_result(original, None), original)
        message = {"type": "message", "role": "user", "content": "long input"}
        self.assertIs(project_tool_result(message, 1), message)

    def test_explicit_limit_requires_a_native_unsigned_integer(self):
        for invalid in (-1, True, 3.0, "3000", 2**64):
            with self.subTest(invalid=invalid), self.assertRaisesRegex(ValueError, "token limit"):
                project_tool_result(result("x"), invalid)
