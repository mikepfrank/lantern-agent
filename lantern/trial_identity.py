"""Host-owned prompt markers and routing settings for a context-policy trial."""

from dataclasses import dataclass
from hashlib import sha256
import re


POLICIES = ("compaction", "max_fit", "batched")


@dataclass(frozen=True)
class TrialIdentity:
    epoch: str
    policy: str
    endpoint: str | None = None

    def __post_init__(self):
        if not isinstance(self.epoch, str) or not 1 <= len(self.epoch) <= 256 or self.policy not in POLICIES:
            raise ValueError("A trial needs a run identifier and a supported context policy.")
        if self.endpoint is not None and (
                not isinstance(self.endpoint, str) or len(self.endpoint) > 128 or
                re.fullmatch(r"[a-z0-9][a-z0-9._-]*(?:/[a-z0-9][a-z0-9._-]*)*", self.endpoint) is None):
            raise ValueError("Supply an OpenRouter endpoint slug such as nebius/fp4.")

    @property
    def marker(self):
        # The marker's first digit already differs between policies. Use spaced
        # digits of equal count to keep token lengths comparable. Rotate the
        # three leading digits across runs to avoid favoring one policy label.
        seed = sha256(self.epoch.encode()).digest()
        slot = (seed[0] + POLICIES.index(self.policy)) % len(POLICIES)
        digits = " ".join(str(byte % 10) for byte in seed[1:17])
        return f"{slot} {digits} (run reference)"

    @property
    def session_id(self):
        digest = sha256((self.epoch + ":" + self.policy).encode()).hexdigest()[:32]
        return "lantern-trial-" + digest

    def prepare(self, unmarked):
        instructions = unmarked.get("instructions") or ""
        if not isinstance(instructions, str):
            raise ValueError("Trial instructions must be text.")
        prepared = {**unmarked, "instructions": self.marker + "\n\n" + instructions, "session_id": self.session_id}
        if self.endpoint is not None:
            prepared["provider"] = {**prepared["provider"], "only": [self.endpoint], "allow_fallbacks": False}
        return prepared

    @staticmethod
    def headers():
        return {"X-OpenRouter-Cache": "false"}
