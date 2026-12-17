"""Frozen lexical policy for reproducing the original static-query experiment."""

import re

_STOP = frozenset(
    """
    the an a and or nor of to with from by that for on at in over into only out about through
    also this there is are be been was were while as where which who what do does did not
    your can you they them their has had have will would could may should must two one all
    more no upon under based current given provide set minimal fault faults root cause causes
    device devices report answer evidence specific line single look please question corresponding
    constraint constraints if then than each between when both either following require required
    """.split()
)


def legacy_terms(text: str) -> tuple[str, ...]:
    """Use the last nonblank public line for historical parity, not as a generic parser."""
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if not lines:
        raise ValueError("blank public query")
    tokens = re.findall(r"(?<![\w])[a-zA-Z]{3,}(?![\w])", lines[-1].lower())
    return tuple(dict.fromkeys(token for token in tokens if token not in _STOP))[:32]
