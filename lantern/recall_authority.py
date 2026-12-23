"""Keep permission language out of recall, with a narrow exception for conversation."""

import re


# Historical evidence, plan cues and externally sourced signals always use
# the strict check, even if an excerpt appears conversational in isolation.
AUTHORITY = re.compile(
    r"\b(?:approv\w*|disapprov\w*|authori[sz]\w*|unauthori[sz]\w*|allow(?:ed|s)?|"
    r"grants?|grant_id|granted|consent\w*|permissions?|permit(?:ted|s)?|rulings?|reviewers?|"
    r"denied|denials?|forbidden|restricted|override|standing concerns?)\b|"
    r"\bconcern\s*#|/(?:release|context)\b|\b(?:you|lantern)\s+(?:may|can)\b", re.I)

_REFLECTION = re.compile(
    r"you[ \t]+can[ \t]+(?:(?:(?:try[ \t]+to[ \t]+)?(?:muse|think|wonder)|"
    r"try[ \t]+(?:musing|thinking|wondering))[ \t]+about|"
    r"(?:reflect|try[ \t]+reflecting)[ \t]+on)\b", re.I)
_COMPOUND = re.compile(r"\b(?:and|or|then|also)\b|[\n\r,;:—]|[.!?]\s+\S", re.I)


def restricted(text: str) -> bool:
    """Screen the full current operator input, before clipping for search."""
    match = AUTHORITY.search(text)
    if not match:
        return False
    # An invitation to think about a topic can seed a turn. Preserve the
    # veto for any other permission or coordinated action in the same input.
    return (not _REFLECTION.match(text, match.start())
            or bool(AUTHORITY.search(text, match.end()) or _COMPOUND.search(text, match.end())))
