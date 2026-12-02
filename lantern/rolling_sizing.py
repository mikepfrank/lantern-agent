"""Budget the serialized parts of a rolling Qwen request before dispatch."""

import math

from .context_measurement import _canonical_bytes, _text_shape
from .rolling_window import RollingWindowError


# The initial live sample had a median near four UTF-8 bytes per reported token.
# Use three for text to leave headroom for denser content and provider framing.
DEFAULT_BYTES_PER_TOKEN = 3
OPAQUE_BYTES_PER_TOKEN = 4


class RollingSizer:
    def __init__(self, bytes_per_token=DEFAULT_BYTES_PER_TOKEN, text_token_count=None):
        if type(bytes_per_token) not in (int, float) or not 1 <= bytes_per_token <= 8:
            raise ValueError("Supply a text-size estimate between 1 and 8 UTF-8 bytes per token.")
        self.bytes_per_token = bytes_per_token
        self.text_token_count = text_token_count

    def text_cost(self, value):
        data = _canonical_bytes(value)
        if self.text_token_count is None:
            return max(1, math.ceil(len(data) / self.bytes_per_token))
        count = self.text_token_count(data.decode("utf-8"))
        if type(count) is not int or count <= 0:
            raise RollingWindowError("The text tokenizer returned an invalid size estimate.")
        return count

    def item_cost(self, item, image_tokens):
        shaped, images, opaque = _text_shape(item)
        opaque_tokens = 0
        if opaque:
            # A provider replay field is serialized for transport. Its tokenizer
            # cost cannot be read off its serialized byte count.
            opaque_bytes = len(_canonical_bytes(item["encrypted_content"])) - 2
            opaque_tokens = math.ceil(opaque_bytes / OPAQUE_BYTES_PER_TOKEN)
        return self.text_cost(shaped) + opaque_tokens + images * max(image_tokens, 256) + 1
